#include "measurement.hpp"

#include <algorithm>
#include <atomic>
#include <future>
#include <iostream>
#include <memory>
#include <utility>
#include <rclcpp/rclcpp.hpp>
#include <rclcpp/serialization.hpp>
#include <rmw/rmw.h>
#include <rpp_communication_benchmarks/msg/packet.hpp>
#include <rpp_communication_benchmarks/srv/echo.hpp>

using Packet = rpp_communication_benchmarks::msg::Packet;
using Echo = rpp_communication_benchmarks::srv::Echo;
using Executor = rclcpp::executors::SingleThreadedExecutor;
using namespace std::chrono_literals;

template<class Message>
void validate(const Message & message, uint64_t expected, size_t bytes)
{
  const auto & payload = message.payload;
  bool valid = message.sequence == expected && payload.size() == bytes;
  if (valid && expected == 0) {
    valid = std::all_of(payload.begin(), payload.end(), [](uint8_t v) {return v == 0x5a;});
  } else if (valid && bytes) {
    valid = payload.front() == 0x5a && payload.back() == 0x5a;
  }
  if (!valid) {throw std::runtime_error("ROS sequence/payload mismatch");}
}

template<class Message, class Factory, class Send>
void measure_sender(
  const bench::json & config, const std::string & transport, Factory make_packet, Send send)
{
  const auto bytes = config.at("payload_bytes").get<size_t>();
  const bool fresh = config.at("buffer_policy") == "fresh";
  const auto prepare = [&] {
      auto packet = make_packet();
      packet->payload.assign(bytes, 0x5a);
      return packet;
    };
  auto prepared = prepare();
  rclcpp::Serialization<Message> serializer;
  rclcpp::SerializedMessage serialized;
  serializer.serialize_message(prepared.get(), &serialized);
  const auto exchange = [&](uint64_t sequence) {
      if (fresh) {
        auto packet = prepare();
        packet->sequence = sequence;
        return send(packet);
      }
      prepared->sequence = sequence;
      return send(prepared);
    };
  bench::measure(config, exchange, serialized.size(), [&] {return exchange(0);},
    {{"transport", transport}, {"rmw", rmw_get_implementation_identifier()}});
}

void run_service(
  const bench::json & config, Executor & executor,
  const rclcpp::Node::SharedPtr & source, const rclcpp::Node::SharedPtr & receiver)
{
  const auto name = config.at("topic").get<std::string>() + "/echo";
  rclcpp::Service<Echo>::SharedPtr service;
  if (receiver) {
    service = receiver->create_service<Echo>(name,
        [](Echo::Request::SharedPtr request, Echo::Response::SharedPtr response) {
          response->sequence = request->sequence;
          response->payload = std::move(request->payload);
      });
  }
  if (!source) {
    executor.spin();
    return;
  }
  const auto client = source->create_client<Echo>(name);
  const auto timeout = std::chrono::duration<double>(config.at("startup_timeout_s").get<double>());
  if (!client->wait_for_service(timeout)) {throw std::runtime_error("Service discovery timed out");}
  const auto bytes = config.at("payload_bytes").get<size_t>();
  const auto call = [&](const Echo::Request::SharedPtr & request) {
      auto future = client->async_send_request(request);
      // Both RPCs wait for the real completion. The runner bounds a stalled
      // run and the report scores the same elapsed-time budget for each call.
      if (executor.spin_until_future_complete(future) != rclcpp::FutureReturnCode::SUCCESS) {
        throw std::runtime_error("Service call interrupted");
      }
      validate(*future.get(), request->sequence, bytes);
      return true;
    };
  measure_sender<Echo::Request>(config, "rmw_service",
    [] {return std::make_shared<Echo::Request>();}, call);
}

void wait_for_match(
  const bench::json & config, const rclcpp::Publisher<Packet>::SharedPtr & publisher,
  const rclcpp::Subscription<Packet>::SharedPtr & subscription = nullptr)
{
  const auto timeout = config.at("startup_timeout_s").get<double>();
  const auto deadline = bench::now_ns() + static_cast<int64_t>(timeout * 1e9);
  while (publisher->get_subscription_count() == 0 ||
    (subscription && subscription->get_publisher_count() == 0))
  {
    if (bench::now_ns() >= deadline) {throw std::runtime_error("ROS discovery timed out");}
    std::this_thread::sleep_for(10ms);
  }
}

void run_topics(
  const bench::json & config, Executor & executor, const rclcpp::QoS & qos,
  const rclcpp::Node::SharedPtr & source, const rclcpp::Node::SharedPtr & receiver)
{
  const auto prefix = config.at("topic").get<std::string>();
  const std::filesystem::path directory = config.at("directory").get<std::string>();
  const auto echo_ready = directory / "echo_ready.json";
  rclcpp::Subscription<Packet>::SharedPtr requests;
  if (receiver) {
    auto echo = receiver->create_publisher<Packet>(prefix + "/reply", qos);
    requests = receiver->create_subscription<Packet>(prefix + "/request", qos,
        [echo](Packet::UniquePtr request) {echo->publish(std::move(request));});
    if (!source) {
      // Discovery is asynchronous on each side. A volatile reply sent before
      // the echo publisher sees its subscriber can lose the only probe.
      wait_for_match(config, echo, requests);
      bench::write_json(echo_ready, {{"matched", true}});
      executor.spin();
      return;
    }
  }
  auto publisher = source->create_publisher<Packet>(prefix + "/request", qos);
  Packet::UniquePtr received;
  auto replies = source->create_subscription<Packet>(prefix + "/reply", qos,
      [&received](Packet::UniquePtr message) {received = std::move(message);});
  wait_for_match(config, publisher, replies);
  const bool local = config.at("placement") == "native";
  if (!local) {
    bench::wait_file(echo_ready, config.at("startup_timeout_s").get<double>());
  }
  const auto bytes = config.at("payload_bytes").get<size_t>();
  const auto send = [&](Packet::UniquePtr & packet) {
      const auto sequence = packet->sequence;
      const auto * original = packet.get();
      const auto * storage = packet->payload.data();
      if (local) {
        // A single subscriber on each leg can hand back the exact allocation.
        publisher->publish(std::move(packet));
      } else {
        publisher->publish(*packet);
      }
      while (!received && rclcpp::ok()) {executor.spin_once();}
      if (!received) {throw std::runtime_error("Topic echo interrupted");}
      validate(*received, sequence, bytes);
      if (local) {
        if (received.get() != original || received->payload.data() != storage) {
          throw std::runtime_error("Intra-process echo copied the application buffer");
        }
        packet = std::move(received);
      } else {
        received.reset();
      }
      return true;
    };
  measure_sender<Packet>(config, local ? "rclcpp_intra_process" : "rmw_inter_process",
    [] {return std::make_unique<Packet>();}, send);
}

void run_stream(
  const bench::json & config, Executor & executor, const rclcpp::QoS & qos,
  const rclcpp::Node::SharedPtr & source, const rclcpp::Node::SharedPtr & receiver)
{
  const auto topic = config.at("topic").get<std::string>() + "/frames";
  const std::filesystem::path directory = config.at("directory").get<std::string>();
  const auto probe = directory / "probe.json";
  const auto bytes = config.at("payload_bytes").get<size_t>();
  std::vector<std::pair<uint64_t, int64_t>> arrivals;
  rclcpp::Subscription<Packet>::SharedPtr subscription;
  std::atomic<bool> stop{false};
  std::future<void> listener;
  if (receiver) {
    subscription = receiver->create_subscription<Packet>(topic, qos,
        [&](Packet::UniquePtr frame) {
          const auto timestamp = bench::now_ns();
          validate(*frame, frame->sequence, bytes);
          if (frame->sequence == 0) {
            bench::write_json(probe, {{"valid", true}});
          } else if (frame->sequence < bench::warmup_sequence) {
            arrivals.emplace_back(frame->sequence, timestamp);
          }
      });
    // The subscriber progresses independently, even during sender sleeps.
    listener = std::async(std::launch::async, [&] {
          while (!stop && rclcpp::ok()) {executor.spin_once(10ms);}
      });
  }
  try {
    if (source) {
      auto publisher = source->create_publisher<Packet>(topic, qos);
      wait_for_match(config, publisher);
      const bool fresh = config.at("buffer_policy") == "fresh";
      const auto send = [&](Packet::UniquePtr & packet) {
          const bool preflight = packet->sequence == 0;
          // A stream has no return leg. Only a fresh buffer can be surrendered.
          if (fresh) {
            publisher->publish(std::move(packet));
          } else {
            publisher->publish(*packet);
          }
          if (!preflight) {return true;}
          const auto deadline = bench::now_ns() + 100000000;
          while (!std::filesystem::exists(probe)) {
            if (bench::now_ns() >= deadline) {return false;}
            std::this_thread::sleep_for(2ms);
          }
          return true;
        };
      measure_sender<Packet>(config, receiver ? "rclcpp_intra_process" : "rmw_inter_process",
        [] {return std::make_unique<Packet>();}, send);
    } else {
      bench::wait_file(directory / "release", config.at("receiver_timeout_s").get<double>());
    }
  } catch (...) {
    stop = true;
    throw;
  }
  if (receiver) {
    stop = true;
    listener.get();
    std::ofstream out(directory / "received.csv");
    out.exceptions(std::ios::badbit | std::ios::failbit);
    out << "sequence,received_ns\n";
    for (const auto & [sequence, timestamp] : arrivals) {
      out << sequence << ',' << timestamp << '\n';
    }
  }
}

int main(int argc, char ** argv)
{
  try {
    bool echo_only;
    const auto config = bench::config_from_args(argc, argv, echo_only);
    rclcpp::init(0, nullptr);
    rclcpp::NodeOptions options;
    options.use_intra_process_comms(
      config.at("placement") == "native" && config.at("protocol") != "service");
    Executor executor;
    rclcpp::Node::SharedPtr source;
    rclcpp::Node::SharedPtr receiver;
    if (!echo_only) {
      source = std::make_shared<rclcpp::Node>("benchmark_source", options);
      executor.add_node(source);
    }
    if (echo_only || config.at("placement") == "native") {
      receiver = std::make_shared<rclcpp::Node>("benchmark_receiver", options);
      executor.add_node(receiver);
    }
    if (echo_only) {
      const std::filesystem::path directory = config.at("directory").get<std::string>();
      bench::write_json(directory / "receiver.json",
        {{"version", 2}, {"protocol", config.at("protocol")}, {"compiler", __VERSION__},
          {"rmw", rmw_get_implementation_identifier()}});
    }
    if (config.at("protocol") == "service") {
      run_service(config, executor, source, receiver);
    } else {
      rclcpp::QoS qos(rclcpp::KeepLast(config.at("qos_depth").get<size_t>()));
      qos.durability_volatile();
      if (config.at("reliability") == "reliable") {qos.reliable();} else {qos.best_effort();}
      if (config.at("protocol") == "stream") {
        run_stream(config, executor, qos, source, receiver);
      } else {
        run_topics(config, executor, qos, source, receiver);
      }
    }
    rclcpp::shutdown();
    return 0;
  } catch (const std::exception & error) {
    std::cerr << error.what() << '\n';
    if (rclcpp::ok()) {rclcpp::shutdown();}
    return 1;
  }
}
