#include <capnp_gen/rpp_interfaces/common/constants.capnp.h>
#include <nav2_msgs/msg/costmap.hpp>
#include <rpp_schema/rpp_interfaces/CostmapSnapshot.hpp>

#include <algorithm>
#include <array>
#include <charconv>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <exception>
#include <iomanip>
#include <iostream>
#include <memory>
#include <numeric>
#include <stdexcept>
#include <string_view>
#include <system_error>
#include <utility>
#include <vector>

namespace
{

using RosCostmap = nav2_msgs::msg::Costmap;
using rpp_schema::rpp_interfaces::Costmap2D;
using rpp_schema::rpp_interfaces::CostmapSnapshot;
using Clock = std::chrono::steady_clock;

constexpr std::size_t input_count = 16;
constexpr std::size_t samples_per_scan = 64;

RosCostmap::ConstSharedPtr make_input(
  std::uint32_t width, std::uint32_t height, std::size_t sequence)
{
  auto message = std::make_shared<RosCostmap>();
  message->header.frame_id = "map";
  message->header.stamp.sec = 1;
  message->header.stamp.nanosec = static_cast<std::uint32_t>(sequence);
  message->metadata.resolution = 0.5F;
  message->metadata.size_x = width;
  message->metadata.size_y = height;
  message->metadata.origin.position.x = -static_cast<double>(width) * 0.25;
  message->metadata.origin.position.y = -static_cast<double>(height) * 0.25;
  message->metadata.origin.orientation.w = 1.0;
  message->data.resize(static_cast<std::size_t>(width) * height);
  for (std::size_t index = 0; index < message->data.size(); ++index) {
    message->data[index] = static_cast<std::uint8_t>((index * 31 + sequence * 17) & 0xFF);
  }
  return message;
}

std::shared_ptr<CostmapSnapshot> make_snapshot(const RosCostmap & message)
{
  auto snapshot = std::make_shared<CostmapSnapshot>();
  snapshot->features() = schema::rpp_interfaces::COSTMAP_PLANAR;
  auto grid = snapshot->planar();
  grid.frameId() = message.header.frame_id;
  grid.originX() = message.metadata.origin.position.x;
  grid.originY() = message.metadata.origin.position.y;
  grid.resolutionM() = message.metadata.resolution;
  grid.width() = message.metadata.size_x;
  grid.height() = message.metadata.size_y;
  grid.timeNs() = static_cast<std::uint64_t>(message.header.stamp.sec) * 1000000000U +
    message.header.stamp.nanosec;
  grid.currentKnown() = false;
  return snapshot;
}

CostmapSnapshot::Const copy_snapshot(const RosCostmap::ConstSharedPtr & message)
{
  auto snapshot = make_snapshot(*message);
  auto cells = snapshot->planar().cells();
  cells.resize(message->data.size());
  auto destination = static_cast<capnp::Data::Builder>(cells);
  std::memcpy(destination.begin(), message->data.data(), message->data.size());
  const auto reader = static_cast<CostmapSnapshot::CapnpType::Reader>(snapshot->as_const());
  return CostmapSnapshot::Const(reader, std::move(snapshot));
}

CostmapSnapshot::Const borrow_snapshot(const RosCostmap::ConstSharedPtr & message)
{
  auto snapshot = make_snapshot(*message);
  const capnp::Data::Reader bytes(message->data.data(), message->data.size());
  auto fields = std::make_unique<rpp::BorrowedDataFields>();
  fields->set(
    rpp::DataConst(bytes, message), CostmapSnapshot::Fields::planar, Costmap2D::Fields::cells);
  const auto reader = static_cast<CostmapSnapshot::CapnpType::Reader>(snapshot->as_const());
  return CostmapSnapshot::Const::construct_with_borrowed(
    reader, std::move(snapshot), std::move(fields));
}

void check_payloads(const RosCostmap::ConstSharedPtr & message)
{
  const auto copied = copy_snapshot(message).planar().cells();
  const auto borrowed = borrow_snapshot(message).planar().cells();
  const auto * original = message->data.data();
  const auto size = message->data.size();
  if (copied.size() != size || borrowed.size() != size || copied.begin() == original ||
    borrowed.begin() != original || std::memcmp(copied.begin(), original, size) != 0)
  {
    throw std::runtime_error("Copy and borrow paths did not expose the expected cell buffers");
  }
}

using AdaptSnapshot = CostmapSnapshot::Const (*)(const RosCostmap::ConstSharedPtr &);

std::uint64_t read_samples(AdaptSnapshot adapt, const RosCostmap::ConstSharedPtr & message)
{
  const auto snapshot = adapt(message);
  const auto cells = snapshot.planar().cells();
  std::uint64_t checksum = 0;
  for (std::size_t sample = 0; sample < samples_per_scan; ++sample) {
    // Both paths retain one owning view and read the same positions across the grid.
    checksum += cells[sample * (cells.size() - 1) / (samples_per_scan - 1)];
  }
  return checksum;
}

struct Measurements
{
  std::vector<double> microseconds;
  std::uint64_t checksum = 0;

  void record(AdaptSnapshot adapt, const RosCostmap::ConstSharedPtr & message)
  {
    const auto start = Clock::now();
    const auto sample_checksum = read_samples(adapt, message);
    const auto elapsed = Clock::now() - start;
    microseconds.push_back(std::chrono::duration<double, std::micro>(elapsed).count());
    checksum += sample_checksum;
  }

  double report(std::string_view label)
  {
    std::sort(microseconds.begin(), microseconds.end());
    const auto count = microseconds.size();
    const auto mean = std::accumulate(microseconds.begin(), microseconds.end(), 0.0) / count;
    std::cout << label << "  mean " << mean << " us  median " << microseconds[count / 2] <<
      " us  p95 " << microseconds[count - count / 20 - 1] << " us\n";
    return mean;
  }
};

std::uint32_t positive_integer(std::string_view argument)
{
  std::uint32_t value{};
  const auto end = argument.data() + argument.size();
  const auto parsed = std::from_chars(argument.data(), end, value);
  if (parsed.ec != std::errc{} || parsed.ptr != end || value == 0) {
    throw std::invalid_argument("Arguments must be positive integers");
  }
  return value;
}

void run(std::uint32_t width, std::uint32_t height, std::uint32_t iterations)
{
  // Cap'n Proto byte lists use a 29-bit element count.
  if (static_cast<std::uint64_t>(width) * height >= (std::uint64_t{1} << 29)) {
    throw std::invalid_argument("Costmap exceeds the Cap'n Proto byte-list limit");
  }

  std::array<RosCostmap::ConstSharedPtr, input_count> inputs;
  for (std::size_t index = 0; index < inputs.size(); ++index) {
    inputs[index] = make_input(width, height, index);
    check_payloads(inputs[index]);
  }

  Measurements copy;
  Measurements borrow;
  copy.microseconds.reserve(iterations);
  borrow.microseconds.reserve(iterations);
  for (std::uint32_t iteration = 0; iteration < iterations; ++iteration) {
    const auto & message = inputs[iteration % inputs.size()];
    // Balance which path gets to read each ROS input first.
    if ((iteration / inputs.size() + iteration % inputs.size()) % 2 == 0) {
      copy.record(copy_snapshot, message);
      borrow.record(borrow_snapshot, message);
    } else {
      borrow.record(borrow_snapshot, message);
      copy.record(copy_snapshot, message);
    }
  }
  if (copy.checksum != borrow.checksum) {
    throw std::runtime_error("Copy and borrow checksums differ");
  }

  std::cout << std::fixed << std::setprecision(3) << width << " x " << height << " cells, " <<
    inputs.front()->data.size() << " bytes per grid, " << iterations << " updates per path, " <<
    samples_per_scan << " cell reads per update\n";
  const auto copy_mean = copy.report("memcpy");
  const auto borrow_mean = borrow.report("borrow");
  std::cout << "Copy / borrow mean time ratio: " << copy_mean / borrow_mean <<
    "  checksum: " << copy.checksum << '\n';
}

}  // namespace

int main(int argc, char ** argv)
{
  if (argc != 1 && argc != 4) {
    std::cerr << "Usage: costmap_buffers [width_cells height_cells updates]\n";
    return 2;
  }
  try {
    // The Jetski local costmap spans 320 m at 0.5 m per cell.
    if (argc == 1) {
      run(640, 640, 2000);
    } else {
      run(positive_integer(argv[1]), positive_integer(argv[2]), positive_integer(argv[3]));
    }
  } catch (const std::exception & error) {
    std::cerr << error.what() << '\n';
    return 1;
  }
}
