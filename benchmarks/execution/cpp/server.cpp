#include <memory>
#include <string>
#include <utility>

#include <rpp_cpp/component_runtime_builder.hpp>
#include <rpp_cpp/parameter_json.hpp>
#include <rpp_cpp/rpp_server_host.hpp>

#include "measure.hpp"

namespace execution_benchmarks
{
// The Python builder launches one host for all foreign roots. Keep the
// standard RPP server and adapters, with per-call debug logging disabled.
void serve(int argc, char ** argv)
{
  rpp::ComponentServerRequest request;
  rpp::params::Parameters parameters;
  rpp::ComponentRequest component;
  std::string connection;
  for (int i = 1; i < argc; i += 2) {
    if (i + 1 == argc) {throw std::invalid_argument("Missing server argument");}
    const std::string key = argv[i];
    const std::string value = argv[i + 1];
    if (key == "--host") {
      request.host = value;
    } else if (key == "--port") {
      request.port = static_cast<std::uint16_t>(std::stoul(value));
    } else if (key == "--home") {
      rpp::RPP_HOME = value;
    } else if (key == "--parameter-context") {
      parameters = rpp::params::parameters_from_json(json::parse(value));
    } else if (key == "--path") {
      component.path = value;
    } else if (key == "--plugin") {
      component.plugin_name = value;
    } else if (key == "--conn") {
      connection = value;
    } else if (key == "--slot") {
      if (component.path.empty() || component.plugin_name.empty() || connection.empty()) {
        throw std::invalid_argument("Incomplete benchmark component specification");
      }
      request.slots.push_back({connection, value, {component}});
      component = {};
      connection.clear();
    } else {
      throw std::invalid_argument("Unexpected component-server argument " + key);
    }
  }
  request.logger = std::make_shared<rpp::RppLogger>(
    rpp::LoggerOptions{rpp::LogLevel::ERROR, "execution_server"});
  rpp::RppDataManager data(rpp::RPP_HOME);
  rpp::ComponentRuntimeBuilder builder(data);
  builder.set_parameter_context(std::move(parameters));
  auto host = builder.build_component_server(request);
  host->run();
  host->close().require_success("close execution host");
}
}  // namespace execution_benchmarks
