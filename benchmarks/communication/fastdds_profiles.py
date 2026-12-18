"""Private Fast DDS profiles for one local ROS benchmark pair."""

import os
import socket
from pathlib import Path


# Small Fast DDS socket queues can stall both directions during fragmented
# 10 MiB service exchanges. Request the same headroom on both endpoints.
TCP_BUFFER_BYTES = 4 * 1024 * 1024
SHM_SEGMENT_BYTES = 64 * 1024 * 1024
SHM_PROFILE = Path(__file__).with_name("fastdds-shm-64m.xml")
TRANSPORTS = {"tcp": "fastdds_tcp_loopback", "shm": "fastdds_shm_64m"}


def loopback_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def tcp_profile(port, receiver):
    listener = f"<listening_ports><port>{port}</port></listening_ports>" if receiver else ""
    # Match the logical discovery port as well as the TCP listener.
    locators = "metatrafficUnicastLocatorList" if receiver else "initialPeersList"
    peers = f"""<builtin><{locators}>
        <locator><tcpv4>
          <address>127.0.0.1</address>
          <physical_port>{port}</physical_port><port>{port}</port>
        </tcpv4></locator>
      </{locators}></builtin>"""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<profiles xmlns="http://www.eprosima.com/XMLSchemas/fastRTPS_Profiles">
  <transport_descriptors>
    <transport_descriptor>
      <transport_id>loopback</transport_id>
      <type>TCPv4</type>
      <sendBufferSize>{TCP_BUFFER_BYTES}</sendBufferSize>
      <receiveBufferSize>{TCP_BUFFER_BYTES}</receiveBufferSize>
      <interfaceWhiteList><address>127.0.0.1</address></interfaceWhiteList>
      <enable_tcp_nodelay>true</enable_tcp_nodelay>
      {listener}
    </transport_descriptor>
  </transport_descriptors>
  <participant profile_name="benchmark" is_default_profile="true">
    <rtps>
      <userTransports><transport_id>loopback</transport_id></userTransports>
      <useBuiltinTransports>false</useBuiltinTransports>
      {peers}
    </rtps>
  </participant>
  <data_writer profile_name="writer" is_default_profile="true">
    <qos><data_sharing><kind>OFF</kind></data_sharing></qos>
  </data_writer>
  <data_reader profile_name="reader" is_default_profile="true">
    <qos><data_sharing><kind>OFF</kind></data_sharing></qos>
  </data_reader>
</profiles>
"""


def environment(directory, transport, port, receiver):
    path = directory / ("receiver.xml" if receiver else "sender.xml")
    xml = tcp_profile(port, receiver) if transport == "tcp" else SHM_PROFILE.read_text(encoding="utf-8")
    path.write_text(xml, encoding="utf-8")
    env = os.environ.copy()
    for name in ("FASTRTPS_DEFAULT_PROFILES_FILE", "FASTDDS_BUILTIN_TRANSPORTS",
                 "SKIP_DEFAULT_XML", "ROS_STATIC_PEERS", "ROS_DISCOVERY_SERVER", "ROS_LOCALHOST_ONLY",
                 "RMW_FASTRTPS_USE_QOS_FROM_XML", "RMW_FASTRTPS_PUBLICATION_MODE"):
        env.pop(name, None)
    env.update(RMW_IMPLEMENTATION="rmw_fastrtps_cpp", FASTDDS_DEFAULT_PROFILES_FILE=str(path),
               ROS_AUTOMATIC_DISCOVERY_RANGE="SYSTEM_DEFAULT")
    return env


def verify(processes, transport, port):
    """Reject silent XML fallback before the measurement barrier."""
    for process in processes:
        maps = Path(f"/proc/{process.pid}/maps").read_text()
        shared = [line for line in maps.splitlines()
                  if "/dev/shm/fastdds" in line or "/dev/shm/fastrtps" in line]
        if transport == "tcp" and shared:
            raise RuntimeError("Fast DDS shared memory detected in TCP benchmark")
        if transport == "shm" and not any(
                int(end, 16) - int(start, 16) >= SHM_SEGMENT_BYTES
                for start, end in (line.split()[0].split("-") for line in shared)):
            raise RuntimeError("Expected Fast DDS 64 MiB shared-memory segment is missing")
    if transport == "shm":
        return
    # Match the established connection to the per-run listener, excluding
    # unrelated TCP traffic and the listening socket itself.
    listener = f"0100007F:{port:04X}"
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        fields = line.split()
        if fields[1] == listener and fields[2].startswith("0100007F:") and fields[3] == "01":
            return
    raise RuntimeError(f"No Fast DDS TCP connection on 127.0.0.1:{port}")
