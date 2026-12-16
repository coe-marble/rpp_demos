#pragma once

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>
#include <nlohmann/json.hpp>

namespace bench
{
using json = nlohmann::json;
using Clock = std::chrono::steady_clock;
inline int64_t now_ns()
{
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
    Clock::now().time_since_epoch()).count();
}
inline void write_json(const std::filesystem::path & path, const json & value)
{
  auto temporary = path;
  temporary += ".tmp";
  {std::ofstream out(temporary); out.exceptions(std::ios::badbit | std::ios::failbit);
    out << value.dump(2);}
  std::filesystem::rename(temporary, path);
}
inline void wait_file(const std::filesystem::path & path, double timeout = 120)
{
  const auto until = now_ns() + static_cast<int64_t>(timeout * 1e9);
  while (!std::filesystem::exists(path)) {
    if (now_ns() >= until) {throw std::runtime_error("Timed out waiting for " + path.string());}
    std::this_thread::sleep_for(std::chrono::milliseconds(2));
  }
}
struct Sample
{
  uint64_t sequence;
  int64_t scheduled_ns, start_ns, end_ns;
  bool ok;
  int64_t missed_before;
};
struct Window
{
  std::vector<Sample> samples;
  json timing;
};
inline int64_t slot_count(double duration, double rate)
{
  const auto product = duration * rate;
  const auto nearest = std::round(product);
  const auto ulp = std::nextafter(product, INFINITY) - product;
  if (nearest > 0 && std::abs(product - nearest) <= ulp) {
    return static_cast<int64_t>(nearest);
  }
  return static_cast<int64_t>(std::ceil(product));
}

template<class Exchange>
Window window(
  const json & config, Exchange && exchange, double duration,
  bool record, uint64_t sequence_start)
{
  const auto rate = config.at("rate_hz").get<double>();
  const auto slots = slot_count(duration, rate);
  Window result;
  if (record) {result.samples.reserve(static_cast<size_t>(slots));}
  auto sequence = sequence_start;
  int64_t index = 0;
  const auto begin = now_ns();
  const int64_t finish = begin + std::llround(duration * 1e9);
  // Derive every release from the origin. A rounded 30 Hz period accumulated
  // over ten seconds would introduce a spurious 301st slot.
  const auto release = [&](int64_t slot) {
      return begin + static_cast<int64_t>(std::ceil(slot * 1e9 / rate));
    };
  while (index < slots) {
    const auto due = release(index);
    auto now = now_ns();
    if (now < due) {
      std::this_thread::sleep_until(Clock::time_point(std::chrono::nanoseconds(due)));
      now = now_ns();
    }
    if (now >= finish) {break;}
    const auto latest = std::min(slots - 1, static_cast<int64_t>((now - begin) * rate / 1e9));
    const auto missed = std::max<int64_t>(0, latest - index);
    index += missed;
    const auto scheduled = release(index);
    const auto start = now_ns();
    const auto ok = exchange(sequence);
    const auto end = now_ns();
    if (record) {result.samples.push_back({sequence, scheduled, start, end, ok, missed});}
    ++sequence;
    ++index;
  }
  const auto end = std::max(finish, now_ns());
  if (end == finish) {
    std::this_thread::sleep_until(Clock::time_point(std::chrono::nanoseconds(finish)));
  }
  result.timing = {{"begin_ns", begin}, {"end_ns", end}, {"elapsed_s", (end - begin) / 1e9},
    {"scheduled_slots", slots}, {"trailing_missed", slots - index},
    {"attempts", sequence - sequence_start}};
  return result;
}

inline constexpr uint64_t warmup_sequence = uint64_t{1} << 63;

template<class Exchange, class Validate>
void measure(
  const json & config, Exchange && exchange, size_t serialized_bytes, Validate && validate,
  const json & metadata = json::object())
{
  const bool streaming = config.at("protocol") == "stream";
  bool preflight_success = false;
  for (size_t attempt = 0; attempt < 3; ++attempt) {
    if (validate()) {
      preflight_success = true;
      break;
    }
  }
  if (!preflight_success && !streaming) {
    throw std::runtime_error("Preflight payload validation failed");
  }
  window(config, exchange, config.at("warmup_s"), false, warmup_sequence);
  const std::filesystem::path directory = config.at("directory").get<std::string>();
  auto ready = metadata;
  ready["version"] = 2;
  ready["protocol"] = config.at("protocol");
  ready["buffer_policy"] = config.at("buffer_policy");
  ready["serialized_message_bytes"] = serialized_bytes;
  ready["preflight_success"] = preflight_success;
  ready["compiler"] = __VERSION__;
  write_json(directory / "ready.json", ready);
  wait_file(directory / "go");
  auto result = window(config, exchange, config.at("duration_s"), true, 1);
  if (streaming) {
    const int64_t cutoff = result.timing.at("end_ns").template get<int64_t>() +
      std::llround(config.at("drain_s").get<double>() * 1e9);
    result.timing["cutoff_ns"] = cutoff;
    std::this_thread::sleep_until(Clock::time_point(std::chrono::nanoseconds(cutoff)));
  }
  write_json(directory / "done.json", result.timing);
  wait_file(directory / "release");
  std::ofstream out(directory / "samples.csv");
  out.exceptions(std::ios::badbit | std::ios::failbit);
  out << "sequence,scheduled_ns,start_ns,end_ns,ok,missed_before\n";
  for (const auto & sample : result.samples) {
    out << sample.sequence << ',' << sample.scheduled_ns << ',' << sample.start_ns << ','
        << sample.end_ns << ',' << sample.ok << ',' << sample.missed_before << '\n';
  }
}
inline json config_from_args(int argc, char ** argv, bool & echo)
{
  std::string path;
  echo = false;
  for (int i = 1; i < argc; ++i) {
    const std::string argument = argv[i];
    if (argument == "--config" && i + 1 < argc) {path = argv[++i];} else if (argument == "--echo") {
      echo = true;
    } else {throw std::invalid_argument("Unknown or incomplete argument: " + argument);}
  }
  if (path.empty()) {throw std::invalid_argument("--config is required");}
  std::ifstream input(path);
  if (!input) {throw std::runtime_error("Cannot read " + path);}
  return json::parse(input);
}
}  // namespace bench
