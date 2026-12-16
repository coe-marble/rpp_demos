#pragma once

#include <memory>
#include <vector>

#include <rpp_plugin_types/replacement_benchmarks/Regulator.hpp>

class PairCpp final : public replacement_benchmarks::Regulator
{
public:
  RPP_COMPONENTS({"children", "List[replacement_benchmarks::Regulator]"})

  rpp::CallbackResult on_configure(const rpp::ComponentContext & context) override
  {
    context_ = &context;
    for (const auto & child : context.enumerate_subcomponent_contexts("children")) {
      children_.push_back(child->get_instance<replacement_benchmarks::Regulator>());
    }
    if (children_.size() != 2) {
      return rpp::CallbackResult::failure("Expected two PI children");
    }
    return {};
  }

  rpp::CallbackResult on_activate(const std::optional<HandoverState::Const> & state) override
  {
    // The composite trial measures a cold subtree rebuild.
    if (state) {return rpp::CallbackResult::failure("No implicit child handover");}
    return context_->activate_subcomponents();
  }

  rpp::CallbackResult on_deactivate() override {return context_->deactivate_subcomponents();}

  rpp::CallbackResult on_cleanup() override
  {
    children_.clear();
    context_ = nullptr;
    return {};
  }

  double step(double error) override
  {
    return 0.5 * (children_[0]->step(error) + children_[1]->step(error));
  }

  double getIntegral() override
  {
    return 0.5 * (children_[0]->getIntegral() + children_[1]->getIntegral());
  }

private:
  const rpp::ComponentContext * context_ = nullptr;
  std::vector<std::shared_ptr<replacement_benchmarks::Regulator>> children_;
};
