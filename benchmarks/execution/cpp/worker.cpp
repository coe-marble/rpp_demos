#include <algorithm>
#include <fstream>
#include <iostream>
#include <memory>
#include <string>
#include <utility>
#include <vector>

#include <pluginlib/class_loader.hpp>
#include <rpp_cpp/component_runtime_builder.hpp>
#include <rpp_plugin_types/execution_benchmarks/Stage.hpp>

#include "baselines.hpp"
#include "measure.hpp"

namespace execution_benchmarks
{
struct Shape
{
  std::size_t stages = 0;
  std::size_t depth = 0;
  std::size_t fanout = 0;

  void visit(const rpp::SubcomponentContext & component, std::size_t level)
  {
    if (!component.is_native() || !component.is_active()) {
      throw std::runtime_error("Expected an active native C++ stage");
    }
    const auto children = component.get_subcomponents();
    ++stages;
    depth = std::max(depth, level);
    fanout = std::max(fanout, children.size());
    for (const auto & child : children) {
      visit(*child.second, level + 1);
    }
  }
};

void measure_stages(const json & config, const rpp::ComponentContext & context)
{
  // Equal checksums alone cannot distinguish a deep tree from a flat script.
  Shape shape;
  for (const auto & slot_name : context.list_subcomponents()) {
    shape.visit(context.get_subcomponent_context(slot_name), 1);
  }
  if (shape.stages != config.at("stages").get<std::size_t>() ||
    shape.depth != config.at("depth").get<std::size_t>() ||
    shape.fanout != config.at("fanout").get<std::size_t>())
  {
    throw std::runtime_error("Loaded RPP tree differs from the planned topology");
  }
  const auto name = config.at("case").get<std::string>();
  const std::string slot = "stage_0";
  if (name == "rpp_guarded_single" || name == "rpp_guarded_concurrent") {
    const std::string selected;
    measure(config, [&](std::uint64_t value) {
        const auto result = context.with_active_component<Stage>(
          slot, selected, [value](Stage & stage) {return stage.step(value);});
        if (!result.second) {
          throw std::runtime_error("Guarded call failed");
        }
        return *result.second;
      });
    return;
  }
  if (name == "rpp_direct") {
    auto stage = context.get_subcomponent_context(slot).get_instance<Stage>();
    measure(config, [&](std::uint64_t value) {return stage->step(value);});
    return;
  }

  std::vector<std::shared_ptr<Stage>> stages;
  for (std::size_t i = 0; i < config.at("roots").size(); ++i) {
    const auto & child = context.get_subcomponent_context("stage_" + std::to_string(i));
    stages.push_back(child.get_instance<Stage>());
  }
  measure(config, [&](std::uint64_t value) {
      for (auto & stage : stages) {
        value = stage->step(value);
      }
      return value;
    });
}

template<class Builder>
void measure_script(const json & config)
{
  const auto name = config.at("case").get<std::string>();
  std::ifstream input(config.at("state").get<std::string>());
  const auto state = json::parse(input);
  rpp::RPP_HOME = state.at("home").get<std::string>();
  rpp::RppDataManager data(rpp::RPP_HOME, state.at("workspace").get<std::string>());
  Builder builder(data);
  const rpp::ScriptRequest request{
    rpp::ScriptDescriptionPath{state.at("scripts").at(name).get<std::string>()},
    std::nullopt, std::nullopt};
  json phases;
  std::int64_t close_start;
  {
    const auto start = now_ns();
    auto script = builder.build_script(request);
    const auto built = now_ns();
    script.configure().require_success("configure script");
    const auto configured = now_ns();
    const auto & context = script.get_context();
    context.activate_subcomponents().require_success("activate stages");
    const auto activated = now_ns();
    phases = {{"construct_ns", built - start}, {"configure_ns", configured - built},
      {"activate_ns", activated - configured}};

    // Drop every cached plugin reference before measuring shutdown.
    measure_stages(config, context);
    const auto stop = now_ns();
    context.deactivate_subcomponents().require_success("deactivate stages");
    const auto deactivated = now_ns();
    script.cleanup().require_success("clean up stages");
    const auto cleaned = now_ns();
    phases["deactivate_ns"] = deactivated - stop;
    phases["cleanup_ns"] = cleaned - deactivated;
    close_start = now_ns();
    script.close().require_success("close script");
  }
  phases["close_destroy_ns"] = now_ns() - close_start;
  const std::filesystem::path directory = config.at("directory").get<std::string>();
  bench::write_json(directory / "lifecycle.json", phases);
}

void run(const json & config)
{
  const auto name = config.at("case").get<std::string>();
  if (name == "plain") {
    measure(config, [](std::uint64_t value) {return plain_step(value);});
  } else if (name == "virtual") {
    auto operation = make_operation();
    measure(config, [&](std::uint64_t value) {return operation->step(value);});
  } else if (name == "pluginlib") {
    pluginlib::ClassLoader<Operation> loader(
      "rpp_execution_benchmarks", "execution_benchmarks::Operation");
    auto operation = loader.createSharedInstance("execution_benchmarks::LoadedOperation");
    measure(config, [&](std::uint64_t value) {return operation->step(value);});
  } else if (name == "ros_intra") {
    measure_ros_intra(config);
  } else if (name == "rpp_guarded_concurrent") {
    measure_script<rpp::ConcurrentComponentRuntimeBuilder>(config);
  } else {
    measure_script<rpp::ComponentRuntimeBuilder>(config);
  }
}
}  // namespace execution_benchmarks

int main(int argc, char ** argv)
{
  try {
    if (argc > 1 && std::string(argv[1]) == "--host") {
      execution_benchmarks::serve(argc, argv);
    } else {
      bool echo = false;
      const auto config = bench::config_from_args(argc, argv, echo);
      if (echo) {throw std::invalid_argument("No echo worker for execution benchmarks");}
      execution_benchmarks::run(config);
    }
    return 0;
  } catch (const std::exception & error) {
    std::cerr << error.what() << '\n';
    return 1;
  }
}
