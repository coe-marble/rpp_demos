#include "baselines.hpp"
#include "kernel.hpp"

namespace execution_benchmarks
{
std::uint64_t plain_step(std::uint64_t value)
{
  return transform(value);
}

class VirtualOperation final : public Operation
{
public:
  std::uint64_t step(std::uint64_t value) override
  {
    return transform(value);
  }
};

std::unique_ptr<Operation> make_operation()
{
  return std::make_unique<VirtualOperation>();
}
}  // namespace execution_benchmarks
