cmake_minimum_required(VERSION 3.16)
project(rpp_communication_benchmarks)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
# Keep the actual compiler invocations beside the installed workers.
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

find_package(ament_cmake REQUIRED)
find_package(rosidl_default_generators REQUIRED)
find_package(rclcpp REQUIRED)
find_package(rmw REQUIRED)
find_package(nlohmann_json REQUIRED)
rosidl_generate_interfaces(${PROJECT_NAME} "msg/Packet.msg" "srv/Echo.srv")
rosidl_get_typesupport_target(packet_typesupport ${PROJECT_NAME} "rosidl_typesupport_cpp")

add_executable(rpp_bench_ros_cpp ../cpp/ros_worker.cpp)
target_include_directories(rpp_bench_ros_cpp PRIVATE ../cpp)
target_link_libraries(rpp_bench_ros_cpp PRIVATE
  rclcpp::rclcpp
  rmw::rmw
  ${packet_typesupport}
  nlohmann_json::nlohmann_json
)
install(TARGETS rpp_bench_ros_cpp RUNTIME DESTINATION bin)

option(RPP_BENCH_BUILD_RPP "Build the RPP script driver as well as the ROS driver" ON)
set(RPP_BENCH_HOME "$ENV{RPP_HOME}" CACHE PATH "Prepared benchmark RPP home")
if(RPP_BENCH_BUILD_RPP)
  find_package(rpp_cpp REQUIRED)
  set(generated "${RPP_BENCH_HOME}/interfaces/cpp")
  set(schema "${generated}/capnp_gen/communication_benchmarks/transport.capnp.c++")
  if(NOT EXISTS "${schema}")
    message(FATAL_ERROR "Run communication/prepare.py first and set RPP_BENCH_HOME to its home directory")
  endif()
  add_executable(rpp_bench_rpp_cpp ../cpp/rpp_worker.cpp "${schema}")
  target_include_directories(rpp_bench_rpp_cpp PRIVATE ../cpp "${generated}")
  target_link_libraries(rpp_bench_rpp_cpp rpp_cpp::rpp_cpp)
  install(TARGETS rpp_bench_rpp_cpp RUNTIME DESTINATION bin)
  option(RPP_BENCH_NATIVE_PYTHON "Build the D5 native Python RPC experiment" OFF)
  if(RPP_BENCH_NATIVE_PYTHON)
    find_package(Python3 REQUIRED COMPONENTS Interpreter Development.Module)
    find_package(pybind11 CONFIG REQUIRED)
    pybind11_add_module(_rpp_bench_native NO_EXTRAS ../cpp/native_client.cpp "${schema}")
    target_include_directories(_rpp_bench_native PRIVATE "${generated}")
    target_link_libraries(_rpp_bench_native PRIVATE rpp_cpp::rpp_cpp)
    install(TARGETS _rpp_bench_native LIBRARY DESTINATION bin)
  endif()
endif()

install(FILES "${CMAKE_BINARY_DIR}/compile_commands.json"
  DESTINATION bin RENAME rpp_communication_compile_commands.json OPTIONAL)

ament_export_dependencies(rosidl_default_runtime)
ament_package()
