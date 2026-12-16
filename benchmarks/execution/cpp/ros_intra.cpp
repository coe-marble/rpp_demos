#include <memory>
#include <string>
#include <utility>

#include <rclcpp/rclcpp.hpp>
#include <rmw/rmw.h>
#include <std_msgs/msg/u_int64.hpp>

#include "kernel.hpp"
#include "measure.hpp"

namespace execution_benchmarks
{
void measure_ros_intra(const json & config)
{
  using Message = std_msgs::msg::UInt64;
  rclcpp::init(0, nullptr);
  rclcpp::NodeOptions options;
  options.use_intra_process_comms(true);
  auto source = std::make_shared<rclcpp::Node>("execution_source", options);
  auto stage = std::make_shared<rclcpp::Node>("execution_stage", options);
  rclcpp::executors::SingleThreadedExecutor executor;
  executor.add_node(source);
  executor.add_node(stage);

  const auto topic = config.at("topic").get<std::string>();
  const auto qos = rclcpp::QoS(1).reliable();
  auto publisher = source->create_publisher<Message>(topic, qos);
  auto packet = std::make_unique<Message>();
  const auto * original = packet.get();
  auto subscription = stage->create_subscription<Message>(
    topic, qos, [&packet](Message::UniquePtr received) {
      received->data = transform(received->data);
      packet = std::move(received);
    });
  if (publisher->get_intra_process_subscription_count() != 1) {
    throw std::runtime_error("Expected one intra-process subscriber");
  }

  // A single publication and executor callback deliver one stage result.
  // Transfer ownership back in the callback so the next call reuses the buffer.
  measure(config, [&](std::uint64_t value) {
      packet->data = value;
      publisher->publish(std::move(packet));
      while (!packet && rclcpp::ok()) {
        executor.spin_once();
      }
      if (packet.get() != original) {
        throw std::runtime_error("Intra-process message ownership was lost");
      }
      return packet->data;
    }, {{"rmw", rmw_get_implementation_identifier()}, {"reused_message", true}});
  rclcpp::shutdown();
}
}  // namespace execution_benchmarks
