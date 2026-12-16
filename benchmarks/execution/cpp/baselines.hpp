#pragma once

#include <cstdint>
#include <memory>

namespace execution_benchmarks
{
class Operation
{
public:
  virtual ~Operation() = default;
  virtual std::uint64_t step(std::uint64_t value) = 0;
};

// Separate translation units keep the plain call out of line and the virtual
// target opaque to the measured loop, without a volatile read per invocation.
std::uint64_t plain_step(std::uint64_t value);
std::unique_ptr<Operation> make_operation();
}  // namespace execution_benchmarks
