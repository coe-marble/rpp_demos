#pragma once

#include <rpp_plugin_types/execution_benchmarks/Stage.hpp>

#include "kernel.hpp"

class ScalarCpp final : public execution_benchmarks::Stage
{
public:
  std::uint64_t step(std::uint64_t value) override
  {
    return execution_benchmarks::transform(value);
  }
};
