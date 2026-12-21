"""Private Fast DDS profiles for one local ROS benchmark pair."""

import os
import socket
from pathlib import Path


# Small Fast DDS socket queues can stall both directions during fragmented
# 10 MiB service exchanges. Request the same headroom on both endpoints.
TCP_BUFFER_BYTES = 4 * 1024 * 1024
# Reproduce the earlier host's explicit buffer ceiling on the same host as
# the larger requests. Change only one Fast DDS setting between adjacent rows.
TCP_FAIRNESS_PROFILES = (
    ("208k-nonblocking", 208 * 1024, True),
    ("4m-nonblocking", TCP_BUFFER_BYTES, True),
    ("4m-blocking", TCP_BUFFER_BYTES, False),
)
SHM_SEGMENT_BYTES = 64 * 1024 * 1024
SHM_PROFILE = Path(__file__).with_name("fastdds-shm-64m.xml")
TRANSPORTS = {"tcp": "fastdds_tcp_loopback", "shm": "fastdds_shm_64m"}


def tcp_buffer_limits():
    """Linux caps explicit socket buffer requests even when setsockopt succeeds."""
    limits = {}
    for name in ("wmem_max", "rmem_max"):
        try:
            limits[name] = int((Path("/proc/sys/net/core") / name).read_text())
        except (OSError, ValueError):
            limits[name] = None
    return limits


def require_fairness_limits(limits):
    """Prevent both buffer sizes silently collapsing to the host's lower limit."""
    for name in ("wmem_max", "rmem_max"):
        if limits.get(name) is None or limits[name] < TCP_BUFFER_BYTES:
            raise ValueError(
                f"TCP fairness requires net.core.wmem_max and net.core.rmem_max >= {TCP_BUFFER_BYTES} "
                f"bytes (wmem_max={limits.get('wmem_max')}, rmem_max={limits.get('rmem_max')}). "
                "Check the Linux host limits. The benchmark does not change them.")


def configure_tcp(plan):
    """Keep the explicit fairness variants separate from automatic selection."""
    tcp_cases = [case for case in plan if case.get("ros_transport") == "tcp"]
    if not tcp_cases:
        return None
    limits = tcp_buffer_limits()
    if tcp_cases[0].get("tcp_fairness"):
        sizes = sorted({case["tcp_buffer_bytes"] for case in tcp_cases})
        return {"requested_buffer_sizes": sizes, **limits}
    capped = any(limit is not None and limit < TCP_BUFFER_BYTES for limit in limits.values())
    for case in tcp_cases:
        # With undersized queues both peers can block writing fragments while
        # neither drains its receive queue. Let reliable DDS repair unsent
        # fragments. Keep the one-way stream's backpressure policy unchanged.
        case["tcp_non_blocking_send"] = capped and case["protocol"] in ("service", "topics")
    return {"requested_buffer_bytes": TCP_BUFFER_BYTES, **limits}


def loopback_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def tcp_profile(port, receiver, *, non_blocking_send=False, buffer_bytes=TCP_BUFFER_BYTES):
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
      <sendBufferSize>{buffer_bytes}</sendBufferSize>
      <receiveBufferSize>{buffer_bytes}</receiveBufferSize>
      <non_blocking_send>{str(non_blocking_send).lower()}</non_blocking_send>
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


def environment(directory, transport, port, receiver, *, non_blocking_send=False,
                buffer_bytes=TCP_BUFFER_BYTES):
    path = directory / ("receiver.xml" if receiver else "sender.xml")
    if transport == "tcp":
        xml = tcp_profile(port, receiver, non_blocking_send=non_blocking_send, buffer_bytes=buffer_bytes)
    else:
        xml = SHM_PROFILE.read_text(encoding="utf-8")
    path.write_text(xml, encoding="utf-8")
    env = os.environ.copy()
    for name in ("FASTRTPS_DEFAULT_PROFILES_FILE", "FASTDDS_BUILTIN_TRANSPORTS",
                 "SKIP_DEFAULT_XML", "ROS_STATIC_PEERS", "ROS_DISCOVERY_SERVER", "ROS_LOCALHOST_ONLY",
                 "RMW_FASTRTPS_USE_QOS_FROM_XML", "RMW_FASTRTPS_PUBLICATION_MODE"):
        env.pop(name, None)
    env.update(RMW_IMPLEMENTATION="rmw_fastrtps_cpp", FASTDDS_DEFAULT_PROFILES_FILE=str(path),
               ROS_AUTOMATIC_DISCOVERY_RANGE="SYSTEM_DEFAULT")
    return env


def tcp_connections(port):
    """Read both directions of established loopback connections to this listener."""
    listener = f"0100007F:{port:04X}"
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        fields = line.split()
        local, peer, state = fields[1:4]
        if state != "01" or listener not in (local, peer):
            continue
        if not (local.startswith("0100007F:") and peer.startswith("0100007F:")):
            continue
        yield local, peer, fields


def stalled_tcp_queues(port):
    """Return evidence only for a matched pair of mutually blocked endpoints."""
    blocked = {}
    try:
        for local, peer, fields in tcp_connections(port):
            # Linux timer 04 is a zero-window probe. A single closed window
            # can just be a slow reader, so require queued data on both ends.
            if fields[5].split(":")[0] != "04":
                continue
            tx_bytes, rx_bytes = (int(value, 16) for value in fields[4].split(":"))
            if not tx_bytes or not rx_bytes:
                continue
            blocked[local, peer] = {"local": local, "peer": peer, "timer": "zero_window_probe",
                                    "tx_bytes": tx_bytes, "rx_bytes": rx_bytes}
            if local != peer and (peer, local) in blocked:
                return [blocked[local, peer], blocked[peer, local]]
    except (OSError, ValueError, IndexError):
        # Optional diagnostics must never replace the original watchdog error.
        return None
    return None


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
    if not any(local == f"0100007F:{port:04X}" for local, _, _ in tcp_connections(port)):
        raise RuntimeError(f"No Fast DDS TCP connection on 127.0.0.1:{port}")
