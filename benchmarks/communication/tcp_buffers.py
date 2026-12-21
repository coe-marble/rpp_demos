"""Read Linux buffer accounting for the benchmark's own loopback connections."""

import os
from pathlib import Path
import socket
import struct

from process_support import proc_tree


# Linux UAPI from netlink.h, inet_diag.h and sock_diag.h. Query one connected
# socket by its exact tuple. The development image does not include iproute2.
NETLINK_SOCK_DIAG = 4
SOCK_DIAG_BY_FAMILY = 20
INET_DIAG_SKMEMINFO = 7
NLMSG_ERROR = 2
NLMSG_HEADER = struct.Struct("=IHHII")
INET_DIAG_MSG = struct.Struct("=4B48s5I")
LOOPBACK = socket.inet_aton("127.0.0.1")


def parse_response(reply, inode):
    length, kind, _, _, _ = NLMSG_HEADER.unpack_from(reply)
    if kind == NLMSG_ERROR:
        code, = struct.unpack_from("=i", reply, NLMSG_HEADER.size)
        raise OSError(-code, os.strerror(-code))
    offset = NLMSG_HEADER.size + INET_DIAG_MSG.size
    if kind != SOCK_DIAG_BY_FAMILY or not offset <= length <= len(reply):
        raise ValueError("Invalid Linux socket diagnostic response")
    if INET_DIAG_MSG.unpack_from(reply, NLMSG_HEADER.size)[-1] != inode:
        raise ValueError("The benchmark socket changed during inspection")
    while offset + 4 <= length:
        size, attribute = struct.unpack_from("=HH", reply, offset)
        if size < 4 or offset + size > length:
            raise ValueError("Invalid Linux socket diagnostic attribute")
        if attribute == INET_DIAG_SKMEMINFO and size >= 20:
            # SK_MEMINFO_RCVBUF and SK_MEMINFO_SNDBUF are limits, whereas
            # the preceding fields measure memory currently in use.
            _, receive, _, send = struct.unpack_from("=4I", reply, offset + 4)
            return {"receive_bytes": receive, "send_bytes": send}
        offset += (size + 3) & ~3
    raise ValueError("Kernel did not report socket buffer sizes")


def socket_buffers(local_port, peer_port, inode):
    extensions = 1 << (INET_DIAG_SKMEMINFO - 1)
    request = struct.pack("=4BI", socket.AF_INET, socket.IPPROTO_TCP, extensions, 0, 0)
    # inet_diag_sockid uses network byte order for ports and addresses,
    # and all-one cookie words for a lookup without a prior socket cookie.
    request += struct.pack("!HH16s16sI8s", local_port, peer_port, LOOPBACK, LOOPBACK, 0, b"\xff" * 8)
    header = NLMSG_HEADER.pack(NLMSG_HEADER.size + len(request), SOCK_DIAG_BY_FAMILY, 1, 1, 0)
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_SOCK_DIAG) as diag:
        diag.settimeout(1)
        diag.sendto(header + request, (0, 0))
        return parse_response(diag.recv(8192), inode)


def worker_connections(roots, listener_port):
    # ROS workers are siblings. RPP starts its receiver as a child of the
    # sender. Match both socket inodes to workers before looking up sizes.
    owners = {}
    for pid in proc_tree(roots):
        for descriptor in Path(f"/proc/{pid}/fd").iterdir():
            try:
                target = os.readlink(descriptor)
            except FileNotFoundError:
                continue
            if target.startswith("socket:["):
                owners[int(target[8:-1])] = "sender" if pid == roots[-1] else "receiver"

    endpoints = {}
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        fields = line.split()
        inode = int(fields[9])
        if inode not in owners or fields[3] != "01":
            continue
        if not all(address.startswith("0100007F:") for address in fields[1:3]):
            continue
        local, peer = (int(address.split(":")[1], 16) for address in fields[1:3])
        if listener_port is None or listener_port in (local, peer):
            endpoints[local, peer] = inode
    for (local, peer), inode in endpoints.items():
        other = endpoints.get((peer, local))
        if owners[inode] == "sender" and owners.get(other) == "receiver":
            yield {"sender": socket_buffers(local, peer, inode),
                   "receiver": socket_buffers(peer, local, other)}


def observe(roots, listener_port, requested_bytes):
    """Keep missing observations visible without discarding the timing trace."""
    evidence = {"requested_bytes": requested_bytes, "verified": False, "connections": []}
    try:
        evidence["connections"] = list(worker_connections(roots, listener_port))
    except (OSError, ValueError, IndexError, struct.error) as error:
        evidence["reason"] = str(error)
        return evidence
    if not evidence["connections"]:
        evidence["reason"] = "No established loopback pair owned by both benchmark workers"
        return evidence
    if requested_bytes is not None:
        # Linux doubles explicit SO_SNDBUF/SO_RCVBUF for bookkeeping. RPP
        # leaves sizing to its transport, so only record its observed values.
        if any(value != 2 * requested_bytes for pair in evidence["connections"]
               for endpoint in pair.values() for value in endpoint.values()):
            evidence["reason"] = "Kernel buffer accounting differs from twice the Fast DDS request"
            return evidence
    evidence["verified"] = True
    return evidence
