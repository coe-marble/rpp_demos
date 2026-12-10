cmake_minimum_required(VERSION 3.16)
project(rpp_costmap_buffer_benchmark)

find_package(ament_cmake REQUIRED)
find_package(nav2_msgs REQUIRED)
find_package(rpp_interfaces REQUIRED)

set(costmap_wrapper "${RPP_INTERFACES_CPP_DIR}/rpp_schema/rpp_interfaces/CostmapSnapshot.hpp")
if(EXISTS "${costmap_wrapper}")
  file(STRINGS "${costmap_wrapper}" borrowed_factory REGEX "construct_with_borrowed")
endif()
if(NOT borrowed_factory)
  message(FATAL_ERROR
    "Regenerate the registered RPP interfaces with borrowed data support. "
    "Set RPP_HOME or RPP_INTERFACES_CPP_DIR to the registry containing those interfaces.")
endif()

set(generated "${RPP_INTERFACES_CPP_DIR}/capnp_gen")
add_executable(costmap_buffers
  costmap_buffers.cpp
  "${generated}/rpp_interfaces/map/costmap.capnp.c++"
  "${generated}/rpp_interfaces/common/constants.capnp.c++"
  "${generated}/rpp_common/anot.capnp.c++")
target_compile_features(costmap_buffers PRIVATE cxx_std_17)
target_link_libraries(costmap_buffers PRIVATE
  nav2_msgs::nav2_msgs__rosidl_typesupport_cpp
  rpp_interfaces::rpp_interfaces)
install(TARGETS costmap_buffers DESTINATION lib/${PROJECT_NAME})

ament_package()
