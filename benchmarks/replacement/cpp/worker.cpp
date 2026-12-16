#include <filesystem>
#include <fstream>
#include <iostream>

#include "operations.hpp"

namespace replacement_benchmarks
{
namespace fs = std::filesystem;

void publish(const fs::path & path, const json & data)
{
  const auto temporary = path.string() + ".tmp";
  std::ofstream output;
  output.exceptions(std::ios::badbit | std::ios::failbit);
  output.open(temporary);
  output << data << '\n';
  output.close();
  fs::rename(temporary, path);
}

void checkpoint(const fs::path & directory, int cycle)
{
  // Sample memory with the same live topology and no per-cycle trace retained.
  const auto label = std::to_string(cycle);
  publish(directory / (label + ".ready"), cycle);
  while (!fs::exists(directory / (label + ".ack"))) {
    std::this_thread::sleep_for(std::chrono::milliseconds(2));
  }
}

void measure(Operation & operation)
{
  auto & trace = operation.trace;
  Window window(operation.runtime, operation.config,
    trace.at("before").at("source").at("id").get<std::string>());
  auto ready = window.ready.get_future();
  std::future<std::vector<Sample>> sibling;
  std::future<std::vector<Sample>> target;
  try {
    sibling = std::async(std::launch::async, [&] {return window.sample(false);});
    if (!window.inactive) {
      target = std::async(std::launch::async, [&] {return window.sample(true);});
    }
    // The parent watchdog also bounds a blocked transport or callback.
    ready.get();
    operation.perform();
    window.resume.store(now_ns());
    trace["start_ns"] = window.start;
    trace["resume_ns"] = window.resume.load();
    trace["cutoff_ns"] = window.cutoff(window.resume.load());
    const auto sibling_samples = sibling.get();
    const auto target_samples = target.valid() ? target.get() : std::vector<Sample>{};
    trace["sibling"] = sibling_samples;
    trace["target"] = target_samples;
    operation.observe(window);
  } catch (...) {
    window.abort.store(true);
    throw;
  }
}

void run(const json & config)
{
  const fs::path directory = config.at("directory").get<std::string>();
  std::ifstream input(config.at("state").get<std::string>());
  const auto state = json::parse(input);
  rpp::RPP_HOME = state.at("home").get<std::string>();
  rpp::RppDataManager data(rpp::RPP_HOME, state.at("workspace").get<std::string>());
  rpp::ConcurrentComponentRuntimeBuilder builder(data, rpp::ClockOptions{}, true);
  const rpp::ScriptRequest request{
    rpp::ScriptDescriptionPath{state.at("script").get<std::string>()},
    std::nullopt, std::nullopt};
  auto script = builder.build_script(request);
  try {
    script.configure().require_success("configure script");
    const auto & sibling = script.get_context().get_subcomponent_context("sibling");
    script.activate_component("sibling", sibling.get_name()).require_success("start sibling");
    const std::string sibling_id = sibling.get_instance_id();
    checkpoint(directory, 0);
    for (int cycle = 1; cycle <= config.at("cycles").get<int>(); ++cycle) {
      {
        Operation operation{script, config, state.at("parts")};
        operation.prepare();
        measure(operation);
        const auto & current = script.get_context().get_subcomponent_context("sibling");
        operation.trace["sibling_unchanged"] =
          current.is_active() && current.get_instance_id() == sibling_id;
        // A failed teardown must not erase the preceding handover evidence.
        publish(directory / (std::to_string(cycle) + ".json"), operation.trace);
        operation.release_targets();
      }
      checkpoint(directory, cycle);
    }
  } catch (...) {
    script.close();
    throw;
  }
  const auto result = script.close();
  publish(directory / "close.json", {{"success", result.success}, {"message", result.message}});
}

}  // namespace replacement_benchmarks

int main(int argc, char ** argv)
{
  try {
    if (argc != 2) {throw std::invalid_argument("Expected worker config path");}
    std::ifstream config(argv[1]);
    replacement_benchmarks::run(nlohmann::json::parse(config));
    return 0;
  } catch (const std::exception & error) {
    std::cerr << error.what() << '\n';
    return 1;
  }
}
