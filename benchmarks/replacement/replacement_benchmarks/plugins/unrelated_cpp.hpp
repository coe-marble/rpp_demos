#pragma once

#include <rpp_plugin_types/replacement_benchmarks/Unrelated.hpp>

class UnrelatedCpp final : public replacement_benchmarks::Unrelated
{
public:
  double echo(double value) override {return value;}
};
