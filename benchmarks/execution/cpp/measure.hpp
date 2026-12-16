#pragma once

#include <cstdint>
#include <filesystem>
#include <stdexcept>
#include <vector>

#include "measurement.hpp"

namespace execution_benchmarks
{
using bench::json;
using bench::now_ns;

struct Batch
{
  std::int64_t elapsed_ns;
  std::uint64_t value;
};

template<class Step>
void measure(const json & config, Step step, json metadata = json::object())
{
  const auto seed = config.at("seed_value").get<std::uint64_t>();
  const auto batch_size = config.at("batch_size").get<std::size_t>();
  const auto warmup = config.at("warmup_batches").get<std::size_t>();
  const std::filesystem::path directory = config.at("directory").get<std::string>();
  std::vector<Batch> samples(config.at("batches").get<std::size_t>());

  if (step(seed) != config.at("expected_first").get<std::uint64_t>()) {
    throw std::runtime_error("Wrong preflight result");
  }
  const auto run_batch = [&](std::uint64_t value) {
      for (std::size_t i = 0; i < batch_size; ++i) {
        value = step(value);
      }
      return value;
    };
  auto value = seed;
  for (std::size_t i = 0; i < warmup; ++i) {
    value = run_batch(value);
  }
  if (value != config.at("expected_warmup").get<std::uint64_t>()) {
    throw std::runtime_error("Wrong warmup result");
  }
  metadata["compiler"] = __VERSION__;
  bench::write_json(directory / "ready.json", metadata);
  bench::wait_file(directory / "go");

  // Exactly two clock reads per batch. Consume every return value in the next
  // call. Keep validation, serialization and process teardown outside timing.
  value = seed;
  for (auto & sample : samples) {
    const auto start = now_ns();
    value = run_batch(value);
    const auto end = now_ns();
    sample = {end - start, value};
  }
  bench::write_json(directory / "done.json", {{"value", value}});
  bench::wait_file(directory / "release");
  auto rows = json::array();
  for (const auto & sample : samples) {
    rows.push_back({{"elapsed_ns", sample.elapsed_ns}, {"value", sample.value}});
  }
  bench::write_json(directory / "samples.json", rows);
}

void measure_ros_intra(const json & config);
void serve(int argc, char ** argv);
}  // namespace execution_benchmarks
