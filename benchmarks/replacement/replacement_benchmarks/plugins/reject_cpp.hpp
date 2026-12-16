#pragma once

#include <rpp_plugin_types/replacement_benchmarks/Regulator.hpp>

class RejectCpp final : public replacement_benchmarks::Regulator
{
public:
  rpp::CallbackResult on_activate(const std::optional<HandoverState::Const> &) override
  {
    return rpp::CallbackResult::failure("Injected activation failure");
  }

  rpp::CallbackResult on_deactivate() override {return {};}
  double step(double) override {throw rpp::LifecycleError("Failed target executed");}
  double getIntegral() override {return 0.0;}
};
