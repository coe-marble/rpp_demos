cmake_minimum_required(VERSION 3.16)
project(rpp_replacement_benchmarks)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

find_package(ament_cmake REQUIRED)
find_package(rpp_cpp REQUIRED)
find_package(Threads REQUIRED)
find_package(nlohmann_json REQUIRED)

set(RPP_BENCH_HOME "$ENV{RPP_HOME}" CACHE PATH "Home created by replacement/prepare.py")
set(generated "${RPP_BENCH_HOME}/interfaces/cpp")
set(schema "${generated}/capnp_gen/replacement_benchmarks/regulator.capnp.c++")
if(NOT EXISTS "${schema}")
  message(FATAL_ERROR "Run replacement/prepare.py and set RPP_BENCH_HOME to its home directory")
endif()

add_executable(rpp_bench_replacement ../cpp/worker.cpp "${schema}")
target_include_directories(rpp_bench_replacement PRIVATE "${generated}")
target_link_libraries(rpp_bench_replacement PRIVATE
  rpp_cpp::rpp_cpp Threads::Threads nlohmann_json::nlohmann_json)
install(TARGETS rpp_bench_replacement RUNTIME DESTINATION bin)
ament_package()
