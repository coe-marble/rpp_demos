#include <pluginlib/class_list_macros.hpp>

#include "baselines.hpp"
#include "kernel.hpp"

namespace execution_benchmarks
{
class LoadedOperation final : public Operation
{
public:
  std::uint64_t step(std::uint64_t value) override
  {
    return transform(value);
  }
};
}  // namespace execution_benchmarks

PLUGINLIB_EXPORT_CLASS(execution_benchmarks::LoadedOperation, execution_benchmarks::Operation)
