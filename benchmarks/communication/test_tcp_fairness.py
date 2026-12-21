"""Check the TCP comparison using synthetic plans and socket metadata."""

import contextlib
import io
import json
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import fastdds_profiles
import report
import run
import tcp_buffers


class TcpFairness(unittest.TestCase):
    def test_one_control_and_three_distinct_profiles_per_repetition(self):
        with tempfile.TemporaryDirectory() as output:
            argv = ["run.py", "--tcp-fairness", "--plan", "--output", output, "--repeats", "2",
                    "--case", "python_to_cpp", "--profile", "large_slow", "--ros-protocol", "service"]
            limits = {"rmem_max": 4194304, "wmem_max": 4194304}
            with patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()) as stream, \
                    patch.object(fastdds_profiles, "tcp_buffer_limits", return_value=limits):
                run.main()
            plan = json.loads(stream.getvalue())
        self.assertEqual(len(plan), 8)
        self.assertEqual(len({case["directory"] for case in plan}), 8)
        for repeat in (1, 2):
            cases = [case for case in plan if case["repeat"] == repeat]
            self.assertEqual(len({report.method(case) for case in cases}), 4)
            self.assertEqual(sum(case["backend"] == "rpp" for case in cases), 1)
            profiles = {(case["tcp_buffer_bytes"], case["tcp_non_blocking_send"])
                        for case in cases if case["backend"] == "ros2"}
            self.assertEqual(profiles, {(212992, True), (4194304, True), (4194304, False)})
            for size, nonblocking in profiles:
                for receiver in (False, True):
                    xml = ET.fromstring(fastdds_profiles.tcp_profile(
                        42000, receiver, buffer_bytes=size, non_blocking_send=nonblocking))
                    self.assertEqual(xml.findtext(".//{*}non_blocking_send"), str(nonblocking).lower())
                    for field in ("sendBufferSize", "receiveBufferSize"):
                        self.assertEqual(int(xml.findtext(f".//{{*}}{field}")), size)

    def test_read_kernel_limits_and_reject_replaced_socket(self):
        message = struct.pack("=4B48s5I", 2, 1, 0, 0, bytes(48), 0, 0, 0, 0, 421)
        # A leading padded attribute should be skipped. Allocations differ from limits.
        attributes = struct.pack("=HHB3x", 5, 8, 0) + struct.pack("=HH4I", 20, 7, 0, 425984, 8, 8388608)
        reply = struct.pack("=IHHII", 16 + len(message + attributes), 20, 0, 1, 0) + message + attributes
        self.assertEqual(tcp_buffers.parse_response(reply, 421),
                         {"receive_bytes": 425984, "send_bytes": 8388608})
        with self.assertRaises(ValueError):
            tcp_buffers.parse_response(reply, 422)

    def test_both_ends_must_match_and_rpp_has_no_size_requirement(self):
        endpoints = {role: {"send_bytes": 8388608, "receive_bytes": 8388608}
                     for role in ("sender", "receiver")}
        with patch.object(tcp_buffers, "worker_connections", return_value=[endpoints]):
            self.assertTrue(tcp_buffers.observe([1, 2], 42000, 4194304)["verified"])
            endpoints["receiver"]["receive_bytes"] = 425984
            self.assertFalse(tcp_buffers.observe([1, 2], 42000, 4194304)["verified"])
            self.assertTrue(tcp_buffers.observe([2], None, None)["verified"])
        with patch.object(tcp_buffers, "worker_connections", side_effect=PermissionError("blocked")):
            self.assertFalse(tcp_buffers.observe([2], None, None)["verified"])

    def test_paired_changes_exclude_unverified_or_missing_controls(self):
        def entry(size, mean, on_time, verified=True):
            return {"failure": None, "result": {
                "configuration": {"tcp_buffer_bytes": size, "tcp_non_blocking_send": True},
                "endpoint": {"tcp_buffers": {"verified": verified}}, "preflight_success": True,
                "successful": 1, "round_trip": {"mean_us": mean}, "within_period_fraction": on_time}}

        small = entry(212992, 8, 0.5)
        valid = entry(4194304, 6, 0.75)
        unverified = entry(4194304, 4, 0.9, verified=False)
        rows = report.tcp_fairness_rows([{"methods": {"a": small, "b": valid}},
                                         {"methods": {"a": small, "b": unverified}}])
        self.assertEqual(rows[0][1:], ["1 / 2", "-25.00%", "+25.00 pp"])
        self.assertEqual(rows[1][1:], ["0 / 2", "—", "—"])
