cmake_minimum_required(VERSION 3.16)
project(rpp_execution_benchmarks)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_INTERPROCEDURAL_OPTIMIZATION OFF)

find_package(ament_cmake REQUIRED)
find_package(rpp_cpp REQUIRED)
find_package(pluginlib REQUIRED)
find_package(rclcpp REQUIRED)
find_package(rmw REQUIRED)
find_package(std_msgs REQUIRED)
find_package(nlohmann_json REQUIRED)

set(RPP_BENCH_HOME "$ENV{RPP_HOME}" CACHE PATH "Home created by execution/prepare.py")
set(generated "${RPP_BENCH_HOME}/interfaces/cpp")
set(schema "${generated}/capnp_gen/execution_benchmarks/stage.capnp.c++")
if(NOT EXISTS "${schema}")
  message(FATAL_ERROR "Run execution/prepare.py and set RPP_BENCH_HOME to its home directory")
endif()

add_library(rpp_bench_operation SHARED ../cpp/pluginlib_operation.cpp)
target_include_directories(rpp_bench_operation PRIVATE ../execution_benchmarks/plugins)
target_link_libraries(rpp_bench_operation PRIVATE pluginlib::pluginlib)
pluginlib_export_plugin_description_file(${PROJECT_NAME} plugins.xml)

add_executable(rpp_bench_execution
  ../cpp/worker.cpp
  ../cpp/baselines.cpp
  ../cpp/ros_intra.cpp
  ../cpp/server.cpp
  "${schema}"
)
target_include_directories(rpp_bench_execution PRIVATE
  ../../communication/cpp ../execution_benchmarks/plugins "${generated}")
target_link_libraries(rpp_bench_execution PRIVATE
  rpp_cpp::rpp_cpp
  nlohmann_json::nlohmann_json
  pluginlib::pluginlib
  rclcpp::rclcpp
  rmw::rmw
  std_msgs::std_msgs__rosidl_typesupport_cpp
)
install(TARGETS rpp_bench_execution RUNTIME DESTINATION bin)
install(TARGETS rpp_bench_operation LIBRARY DESTINATION lib)
ament_package()
