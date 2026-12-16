#pragma once

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <ctime>
#include <future>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

#include <nlohmann/json.hpp>
#include <rpp_cpp/component_runtime_builder.hpp>
#include <rpp_plugin_types/replacement_benchmarks/Regulator.hpp>

namespace replacement_benchmarks
{
using json = nlohmann::json;
using Clock = std::chrono::steady_clock;
using Nanoseconds = std::chrono::nanoseconds;
using Runtime = rpp::ConcurrentScriptRuntime;
using Time = std::int64_t;

inline Time now_ns()
{
  return std::chrono::duration_cast<Nanoseconds>(Clock::now().time_since_epoch()).count();
}

inline Time thread_cpu_ns()
{
  timespec stamp{};
  if (clock_gettime(CLOCK_THREAD_CPUTIME_ID, &stamp) != 0) {
    throw std::runtime_error("Cannot sample thread CPU time");
  }
  return stamp.tv_sec * 1000000000LL + stamp.tv_nsec;
}

struct Sample
{
  Time due;
  Time start;
  Time end;
  bool paused;
  bool resumed;
  std::optional<double> output;
};

inline void to_json(json & record, const Sample & sample)
{
  record = {{"due_ns", sample.due}, {"start_ns", sample.start}, {"end_ns", sample.end},
    {"paused", sample.paused}, {"resumed", sample.resumed},
    {"output", sample.output ? json(*sample.output) : json(nullptr)}};
}

inline bool admitted(const Runtime & runtime, const std::string & id)
{
  return runtime.get_context().with_active_component<Regulator>(
    "target", "", [](Regulator &) {}, id).first;
}

struct Window
{
  const Runtime & runtime;
  const std::string source_id;
  const Time period;
  const Time load;
  const Time hold;
  const int before;
  const int after;
  const bool inactive;
  const bool pause_for_snapshot;
  const bool reload;
  const Time start;
  std::promise<void> ready;
  std::atomic<Time> resume{0};
  std::atomic<bool> abort{false};

  // Written only by the controlled call. Read after both futures are joined.
  Time drain_observed = 0;
  bool admitted_during_drain = false;
  Time held_call_finished = 0;

  Window(const Runtime & script, const json & config, const std::string & id)
  : runtime(script), source_id(id), period(config.at("period_ns").get<Time>()),
    load(period * config.at("load_percent").get<int>() / 100),
    hold(config.at("case") == "in_flight" ? config.at("hold_ns").get<Time>() : 0),
    before(config.at("before").get<int>()), after(config.at("after").get<int>()),
    inactive(config.at("case") == "inactive"),
    pause_for_snapshot(!config.at("candidate").is_null()),
    reload(config.at("operation") == "reload"), start(now_ns() + period)
  {}

  Time cutoff(Time resumed) const
  {
    // Count exactly 'after' additional releases on the original time grid.
    const auto elapsed_slots = (resumed - start + period - 1) / period;
    return start + (elapsed_slots + after) * period;
  }

  void hold_guard()
  {
    ready.set_value();
    // Establish overlap by observing the closed gate while this call is
    // counted. A fixed sleep alone can race a descheduled lifecycle owner.
    const auto deadline = Clock::now() + std::chrono::seconds(2);
    while (Clock::now() < deadline) {
      for (const auto & status : runtime.get_subcomponent_statuses("target")) {
        if (status.instance_id == source_id && status.transition && !status.callable &&
          status.in_flight > 0)
        {
          drain_observed = now_ns();
          admitted_during_drain = admitted(runtime, source_id);
          std::this_thread::sleep_for(Nanoseconds(hold));
          return;
        }
      }
      std::this_thread::yield();
    }
  }

  std::vector<Sample> sample(bool target)
  {
    std::vector<Sample> samples;
    samples.reserve(before + after + 64);
    const std::string slot = target ? "target" : "sibling";
    const bool trigger_owner = target != inactive;
    bool signalled = false;
    int completed = 0;
    for (auto due = start; !abort.load(); due += period) {
      std::this_thread::sleep_until(Clock::time_point(Nanoseconds(due)));
      const auto began = now_ns();
      // Leave holes for expired releases. The report charges each hole once.
      due += std::max<Time>(0, (began - due) / period) * period;
      const Time resumed = resume.load();
      if (resumed && due >= cutoff(resumed)) {break;}
      const bool paused = target && signalled && !resumed && pause_for_snapshot;
      std::optional<double> output;
      if (!paused) {
        const bool overlap = target && hold && !signalled && completed + 1 == before;
        std::optional<std::string_view> expected;
        // A reload can publish a fresh UUID before the owner returns. Don't
        // consume its first command under the outgoing registration.
        if (target && reload && !resumed) {expected = source_id;}
        auto result = runtime.get_context().with_active_component<Regulator>(
          slot, "", [&](Regulator & regulator) {
            if (overlap) {
              signalled = true;
              hold_guard();
            }
            if (load) {
              const auto end_cpu = thread_cpu_ns() + load;
              while (thread_cpu_ns() < end_cpu) {}
            }
            const auto value = regulator.step(1.0);
            if (overlap) {held_call_finished = now_ns();}
            return value;
          }, expected);
        if (result.second && std::isfinite(*result.second)) {
          output = *result.second;
          ++completed;
        }
      }
      samples.push_back({due, began, now_ns(), paused, resumed != 0, output});
      if (trigger_owner && !signalled && completed == before) {
        signalled = true;
        ready.set_value();
      }
      if (!signalled && trigger_owner && !output) {
        ready.set_exception(std::make_exception_ptr(std::runtime_error("Invalid preflight")));
        break;
      }
    }
    return samples;
  }
};
}  // namespace replacement_benchmarks
