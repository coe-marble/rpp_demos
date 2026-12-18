// D5 prototype. One TCP connection handles both lifecycle and data.
// The data connection and every KJ object belong to the measurement thread.
#include <pybind11/pybind11.h>
#include <memory>
#include <thread>
#include "rpp_cpp/adapter_bases.hpp"
#include "rpp_cpp/plugin_runtime.capnp.h"
#include "capnp_gen/communication_benchmarks/transport.capnp.h"

namespace py = pybind11;
namespace
{
using Endpoint = schema::communication_benchmarks::Endpoint;

// Python memoryview retains this exporter, which owns the response. The
// benchmark consumes and releases replies on the calling thread.
struct Reply
{
  capnp::Response<Endpoint::ExchangeResults> response;
  bool borrowed;
};

class Client
{
public:
  Client(uint16_t port, double timeout_seconds)
  : context("127.0.0.1", port, std::chrono::seconds(5), &io),
    timeout(static_cast<int64_t>(timeout_seconds * 1e6) * kj::MICROSECONDS)
  {
    runtime = context.get_client().castAs<rpp::runtime::PluginRuntime>();
    auto request = runtime.getComponentCapabilityRequest();
    request.setName("benchmark");
    auto response = wait(request.send());
    endpoint = response.getPluginRef().castAs<Endpoint>();
    auto listing = wait(runtime.listComponentsRequest().send());
    auto components = listing.getComponents();
    if (components.size() != 1 || components[0].getConnectionName() != "benchmark") {
      throw std::runtime_error("Expected one benchmark component");
    }
    auto id = components[0].getInstanceId();
    transition(runtime.configureComponentRequest(), id);
    transition(runtime.activateComponentRequest(), id);
  }

  void shutdown()
  {
    wait(runtime.shutdownRequest().send());
  }

  std::unique_ptr<Reply> exchange(uint64_t sequence, py::bytes payload, bool borrow)
  {
    if (owner != std::this_thread::get_id()) {
      throw std::runtime_error("Native RPC must run on its owning thread");
    }
    auto size = static_cast<size_t>(PyBytes_GET_SIZE(payload.ptr()));
    auto ptr = reinterpret_cast<const kj::byte *>(PyBytes_AS_STRING(payload.ptr()));
    capnp::Data::Reader data(ptr, size);
    std::shared_ptr<const void> pin;
    if (borrow && size >= rpp::RPC_MIN_BORROW_BYTES) {
      // The write may survive a timeout. Release the Python reference only
      // when the last outgoing frame has been destroyed, with the GIL held.
      auto ref = payload.inc_ref().ptr();
      pin = rpp::pin_rpc_input({ptr, [ref](const void *) {
          py::gil_scoped_acquire lock;
          Py_DECREF(ref);
        }}, size);
    }
    py::gil_scoped_release unlock;
    auto request = endpoint.exchangeRequest();
    auto packet = request.initPacket();
    packet.setSequence(sequence);
    bool adopted = pin && rpp::try_write_rpc_data(packet, data,
        [&](auto orphan) {packet.adoptPayload(kj::mv(orphan));});
    if (!adopted) {packet.setPayload(data);}
    pin.reset();
    return std::unique_ptr<Reply>(new Reply{wait(request.send()), adopted});
  }

private:
  template<typename Request>
  void transition(Request request, capnp::Text::Reader id)
  {
    request.initInstanceIds(1).set(0, id);
    auto response = wait(request.send());
    auto result = response.getResult();
    if (!result.getSuccess()) {throw std::runtime_error(result.getMessage().cStr());}
  }

  template<typename T>
  capnp::Response<T> wait(capnp::RemotePromise<T> promise)
  {
    return io.provider->getTimer().timeoutAfter(timeout, promise.dropPipeline()).wait(io.waitScope);
  }

  const std::thread::id owner = std::this_thread::get_id();
  kj::AsyncIoContext io = kj::setupAsyncIo();
  rpp::RppRuntimeClientContext context;
  kj::Duration timeout;
  rpp::runtime::PluginRuntime::Client runtime{nullptr};
  Endpoint::Client endpoint{nullptr};
};
}  // namespace

PYBIND11_MODULE(_rpp_bench_native, module)
{
  py::class_<Reply>(module, "Reply", py::buffer_protocol())
    .def_readonly("borrowed", &Reply::borrowed)
    .def_property_readonly("sequence", [](Reply & reply) {
        return reply.response.getPacket().getSequence();
      })
    .def_buffer([](Reply & reply) {
        auto bytes = reply.response.getPacket().getPayload();
        return py::buffer_info(bytes.begin(), bytes.size(), true);
      });
  py::class_<Client>(module, "Client")
    .def(py::init<uint16_t, double>(), py::call_guard<py::gil_scoped_release>())
    .def("shutdown", &Client::shutdown, py::call_guard<py::gil_scoped_release>())
    .def("exchange", &Client::exchange, py::arg("sequence"), py::arg("payload").noconvert(),
      py::arg("borrow") = true, py::keep_alive<0, 1>());
}
