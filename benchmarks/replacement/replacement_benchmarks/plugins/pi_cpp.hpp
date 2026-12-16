#pragma once

#include <rpp_plugin_types/replacement_benchmarks/Regulator.hpp>

class PiCpp final : public replacement_benchmarks::Regulator
{
public:
  rpp::CallbackResult on_activate(const std::optional<HandoverState::Const> & state) override
  {
    integral_ = state ? state->integral() : 0.0;
    return {};
  }

  rpp::CallbackResult on_deactivate() override {return {};}

  double step(double error) override
  {
    integral_ += 0.125 * error;
    return 0.5 * error + integral_;
  }

  double getIntegral() override {return integral_;}

private:
  double integral_ = 0.0;
};
