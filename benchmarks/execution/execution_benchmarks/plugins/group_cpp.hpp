#pragma once

#include <memory>
#include <vector>

#include <rpp_cpp/plugin.hpp>
#include <rpp_plugin_types/execution_benchmarks/Stage.hpp>

#include "kernel.hpp"

class GroupCpp final : public execution_benchmarks::Stage
{
public:
  RPP_COMPONENTS({"children", "List[execution_benchmarks::Stage]"})

  rpp::CallbackResult on_configure(const rpp::ComponentContext & context) override
  {
    context_ = &context;
    // Membership is fixed until cleanup. Resolve children once, outside timing
    // of step(), and release the cached instances before the runtime closes.
    children_.clear();
    for (const auto & child : context.enumerate_subcomponent_contexts("children")) {
      children_.push_back(child->get_instance<execution_benchmarks::Stage>());
    }
    return {};
  }

  rpp::CallbackResult on_activate() override
  {
    return context_->activate_subcomponents();
  }

  rpp::CallbackResult on_deactivate() override
  {
    return context_->deactivate_subcomponents();
  }

  rpp::CallbackResult on_cleanup() override
  {
    children_.clear();
    context_ = nullptr;
    return {};
  }

  std::uint64_t step(std::uint64_t value) override
  {
    // The composite itself contributes exactly one stage, even when empty.
    value = execution_benchmarks::transform(value);
    for (auto & child : children_) {
      value = child->step(value);
    }
    return value;
  }

private:
  const rpp::ComponentContext * context_ = nullptr;
  std::vector<std::shared_ptr<execution_benchmarks::Stage>> children_;
};
