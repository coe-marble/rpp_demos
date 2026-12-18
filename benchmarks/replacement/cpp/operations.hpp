#pragma once

#include <utility>

#include "sampling.hpp"

namespace replacement_benchmarks
{
inline const char * state_name(rpp::LifecycleState state)
{
  using State = rpp::LifecycleState;
  switch (state) {
    case State::UNLOADED:
      return "unloaded";
    case State::UNCONFIGURED:
      return "unconfigured";
    case State::INACTIVE:
      return "inactive";
    case State::ACTIVE:
      return "active";
    case State::ERROR:
      return "error";
  }
  throw std::logic_error("Unknown lifecycle state");
}

inline json snapshot(const Runtime & runtime)
{
  json entries = json::object();
  for (const auto & status : runtime.get_subcomponent_statuses("target")) {
    if (status.instance_id.empty()) {continue;}
    const auto & view = runtime.get_context().get_subcomponent_context("target", status.name);
    json children = json::array();
    for (const auto & child : view.get_subcomponents()) {
      children.push_back({{"id", child.second->get_instance_id()},
          {"state", state_name(child.second->get_state())}});
    }
    entries[status.name] = {{"state", state_name(status.state)}, {"id", status.instance_id},
      {"callable", status.callable}, {"native", view.is_native()}, {"children", children}};
  }
  return entries;
}

inline double integral(const Runtime & runtime, const std::string & slot)
{
  auto value = runtime.get_context().with_active_component<Regulator>(
    slot, "", [](Regulator & regulator) {return regulator.getIntegral();});
  if (!value.second || !std::isfinite(*value.second)) {
    throw std::runtime_error("Cannot read integral from " + slot);
  }
  return *value.second;
}

inline rpp::HandoverState handover(double integral_value)
{
  Regulator::HandoverState state;
  state.integral() = integral_value;
  return rpp::HandoverState(Regulator::HandoverState::Const(std::move(state)));
}

// One lifecycle owner per script. Retain the actual callback result, including
// failed attempts, separately from any action taken to restore service.
struct Operation
{
  const Runtime & runtime;
  const json & config;
  const json & parts;
  json trace = json::object();

  template<class Callback>
  rpp::CallbackResult phase(const std::string & name, Callback callback)
  {
    const auto start = now_ns();
    auto result = callback();
    const auto end = now_ns();
    trace["phases"][name] = {{"start_ns", start}, {"end_ns", end},
      {"success", result.success}, {"message", result.message}};
    return result;
  }

  void prepare_component(
    const std::string & name, const std::string & kind, const std::string & prefix = "")
  {
    const auto path = parts.at(kind).get<std::string>();
    phase(prefix + "load_" + name, [&] {
        return runtime.load_component("target", name, path);
      }).require_success("load " + name);
    phase(prefix + "configure_" + name, [&] {
        return runtime.configure_component("target", name);
      }).require_success("configure " + name);
    const auto & view = runtime.get_context().get_subcomponent_context("target", name);
    if (view.is_native() != (kind != "python")) {
      throw std::runtime_error("Unexpected placement for " + name);
    }
  }

  void prepare()
  {
    prepare_component("source", config.at("source").get<std::string>(), "initial_");
    if (config.at("case") != "inactive") {
      runtime.activate_component("target", "source").require_success("start source");
    }
    if (!config.at("candidate").is_null()) {
      prepare_component("candidate", config.at("candidate").get<std::string>());
    }
    trace["before"] = snapshot(runtime);
    trace["sibling_integral"] = integral(runtime, "sibling");
  }

  void recover_source(double captured)
  {
    // A failed activation may still own active resources. Stop it explicitly
    // before attempting to reactivate the old entry in this exclusive slot.
    auto stopped = phase("stop_failed_candidate", [&] {
          return runtime.deactivate_component("target", "candidate");
      });
    if (stopped.success) {
      auto recovered = phase("recover_source", [&] {
            return runtime.activate_component("target", "source", handover(captured));
        });
      trace["recovered"] = recovered.success;
    } else {
      trace["recovered"] = false;
    }
  }

  void lose_host(double captured)
  {
    const auto result = runtime.get_context().with_active_component<Regulator>(
      "target", "source", [](Regulator & regulator) {return regulator.step(-1.0);});
    trace["decision_ns"] = now_ns();
    trace["rpc_failed"] = !result.first;
    trace["at_failure"] = snapshot(runtime);
    // Keep the failed callback visible. Unload must drain the slot and
    // confirm host exit before it can release a still-active registration.
    auto stopped = phase("stop_lost_host", [&] {
          return runtime.deactivate_component("target", "source");
      });
    if (!stopped.success) {
      stopped = phase("unload_lost_host", [&] {
            return runtime.unload_component("target", "source");
        });
    }
    bool recovered = false;
    if (stopped.success) {
      recovered = phase("recover_native", [&] {
            return runtime.activate_component("target", "candidate", handover(captured));
        }).success;
    }
    trace["recovered"] = recovered;
  }

  void switch_prepared()
  {
    const auto capture_start = now_ns();
    const auto captured = integral(runtime, "target");
    trace["capture_ns"] = now_ns() - capture_start;
    trace["captured"] = captured;
    if (config.at("case") == "external_loss") {
      trace["fault_ns"] = now_ns();
      lose_host(captured);
      return;
    }
    phase("stop_source", [&] {
        return runtime.deactivate_component("target", "source");
      }).require_success("deactivate source");
    auto result = phase("activate_candidate", [&] {
          auto state = config.at("warm").get<bool>() ? handover(captured) : rpp::HandoverState{};
          return runtime.activate_component("target", "candidate", std::move(state));
      });
    trace["decision_ns"] = trace.at("phases").at("activate_candidate").at("end_ns");
    if (config.at("case") == "activation_failure" && !result.success) {
      trace["at_failure"] = snapshot(runtime);
      recover_source(captured);
    } else {
      result.require_success("activate candidate");
    }
  }

  void perform()
  {
    const auto operation = config.at("operation").get<std::string>();
    trace["request_ns"] = now_ns();
    if (operation == "reload") {
      phase("reload", [&] {
          return runtime.reload_component("target", "source", {}, std::chrono::seconds(5));
        }).require_success("reload");
    } else if (operation == "rebuild") {
      phase("unload", [&] {
          return runtime.unload_component("target", "source");
        }).require_success("unload");
      prepare_component("source", "cpp");
    } else if (operation == "admission") {
      phase("admit", [&] {
          return runtime.load_component("target", "candidate",
            parts.at("unrelated").get<std::string>());
        });
    } else if (operation == "switch") {
      switch_prepared();
    } else if (operation != "reference") {
      throw std::invalid_argument("Unknown replacement operation");
    }
    if (!trace.contains("decision_ns")) {trace["decision_ns"] = now_ns();}
  }

  void observe(const Window & window)
  {
    trace["after"] = snapshot(runtime);
    trace["old_id_admitted"] = admitted(runtime, window.source_id);
    trace["drain_observed_ns"] = window.drain_observed;
    trace["admitted_during_drain"] = window.admitted_during_drain;
    trace["held_call_finished_ns"] = window.held_call_finished;
    if (!window.inactive && trace.value("recovered", true)) {
      trace["final_integral"] = integral(runtime, "target");
    }
  }

  void release_targets()
  {
    if (config.at("case") == "external_loss") {return;}
    for (const auto & status : runtime.get_subcomponent_statuses("target")) {
      if (!status.instance_id.empty()) {
        runtime.unload_component("target", status.name).require_success("release " + status.name);
      }
    }
  }
};
}  // namespace replacement_benchmarks
