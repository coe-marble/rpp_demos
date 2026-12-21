"""Transport selection must not silently fall back to another profile."""

import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import fastdds_profiles as profiles


class FastDDSProfiles(unittest.TestCase):
    def test_capped_queues_change_only_tcp_request_reply(self):
        plan = [{"ros_transport": "tcp", "protocol": name} for name in ("service", "topics", "stream")]
        plan.extend([{"ros_transport": "shm", "protocol": "service"}, {"protocol": "rpc"}])
        with patch.object(profiles, "tcp_buffer_limits", return_value={"wmem_max": 212992, "rmem_max": 212992}):
            limits = profiles.configure_tcp(plan)
        self.assertEqual(limits["requested_buffer_bytes"], profiles.TCP_BUFFER_BYTES)
        self.assertEqual([case.get("tcp_non_blocking_send") for case in plan],
                         [True, True, False, None, None])
        for receiver in (True, False):
            xml = ET.fromstring(profiles.tcp_profile(42000, receiver, non_blocking_send=True))
            self.assertEqual(xml.findtext(".//{*}non_blocking_send"), "true")
        uncapped = {"wmem_max": profiles.TCP_BUFFER_BYTES, "rmem_max": profiles.TCP_BUFFER_BYTES}
        with patch.object(profiles, "tcp_buffer_limits", return_value=uncapped):
            profiles.configure_tcp(plan)
        self.assertFalse(any(case.get("tcp_non_blocking_send") for case in plan))

    def test_zero_window_probes_must_belong_to_both_ends_of_one_connection(self):
        server = "0: 0100007F:A410 0100007F:C001 01 0006998D:00066238 04:0000045D\n"
        client = "1: 0100007F:C001 0100007F:A410 01 00069C0D:000666F0 04:0000045D\n"
        with patch.object(Path, "read_text", return_value="header\n" + server + client):
            queues = profiles.stalled_tcp_queues(42000)
            self.assertEqual(len(queues), 2)
            self.assertIsNone(profiles.stalled_tcp_queues(42001))
        for other in ("", client.replace("C001", "C002"), client.replace("04:", "01:")):
            with patch.object(Path, "read_text", return_value="header\n" + server + other):
                self.assertIsNone(profiles.stalled_tcp_queues(42000))

    def test_pair_uses_only_the_requested_transport(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {
            "FASTDDS_DEFAULT_PROFILES_FILE": "inherited.xml",
            "FASTDDS_BUILTIN_TRANSPORTS": "DEFAULT",
            "RMW_IMPLEMENTATION": "rmw_cyclonedds_cpp",
        }):
            for mode in ("tcp", "shm"):
                for receiver in (True, False):
                    env = profiles.environment(Path(root), mode, 42000, receiver)
                    self.assertEqual(env["RMW_IMPLEMENTATION"], "rmw_fastrtps_cpp")
                    self.assertNotIn("FASTDDS_BUILTIN_TRANSPORTS", env)
                    xml = ET.parse(env["FASTDDS_DEFAULT_PROFILES_FILE"])
                    self.assertEqual(xml.findtext(".//{*}useBuiltinTransports"), "false")
                    self.assertEqual([k.text for k in xml.findall(".//{*}data_sharing/{*}kind")],
                                     ["OFF", "OFF"])
                    self.assertEqual(xml.findtext(".//{*}type"), "TCPv4" if mode == "tcp" else "SHM")
                    if mode == "tcp":
                        self.assertEqual(xml.findtext(".//{*}non_blocking_send"), "false")
                        for field in ("sendBufferSize", "receiveBufferSize"):
                            self.assertEqual(int(xml.findtext(f".//{{*}}{field}")), profiles.TCP_BUFFER_BYTES)
                        self.assertEqual(xml.findtext(".//{*}physical_port"), "42000")
                        self.assertEqual(xml.findtext(".//{*}listening_ports/{*}port"),
                                         "42000" if receiver else None)
                    else:
                        self.assertEqual(int(xml.findtext(".//{*}segment_size")), profiles.SHM_SEGMENT_BYTES)
            self.assertEqual(os.environ["FASTDDS_DEFAULT_PROFILES_FILE"], "inherited.xml")

    def test_preflight_rejects_fallback(self):
        workers = [SimpleNamespace(pid=123)]
        with patch.object(Path, "read_text", return_value=""):
            with self.assertRaisesRegex(RuntimeError, "No Fast DDS TCP connection"):
                profiles.verify(workers, "tcp", 42000)
            with self.assertRaisesRegex(RuntimeError, "segment is missing"):
                profiles.verify(workers, "shm", None)
        with patch.object(Path, "read_text", return_value="10000000-14000000 rw-s /dev/shm/fastdds_abc"):
            with self.assertRaisesRegex(RuntimeError, "shared memory detected"):
                profiles.verify(workers, "tcp", 42000)
            profiles.verify(workers, "shm", None)
