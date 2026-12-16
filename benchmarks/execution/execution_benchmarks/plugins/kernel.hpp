#pragma once

#include <cstdint>

namespace execution_benchmarks
{
// Every stage consumes the previous result. Unsigned overflow defines the
// same modulo-2^64 arithmetic for native, ROS and remote implementations.
inline std::uint64_t transform(std::uint64_t value)
{
  return value * 6364136223846793005ULL + 1442695040888963407ULL;
}
}  // namespace execution_benchmarks
