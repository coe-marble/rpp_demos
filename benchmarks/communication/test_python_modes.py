"""Check paired RPC modes and the shared benchmark release schedule."""

import asyncio
import contextlib
import io
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

import measurement
import report
import run


class PythonModes(unittest.TestCase):
    def plan(self, *options):
        with tempfile.TemporaryDirectory() as directory:
            args = ["run.py", "--plan", "--output", directory, "--case", "python_subprocess",
                    "--profile", "small_fast", "--repeats", "1", *options]
            with patch.object(sys, "argv", args), contextlib.redirect_stdout(io.StringIO()) as output:
                run.main()
            return json.loads(output.getvalue())

    def test_default_and_paired_reports(self):
        default = self.plan()
        self.assertEqual(len(default), 3)
        self.assertEqual([c["python_mode"] for c in default if c["backend"] == "rpp"], ["sync"])
        plan = self.plan("--rpp-python-mode", "sync", "async", "--include-python-view")
        self.assertEqual(len(plan), 6)
        self.assertEqual(len({c["directory"] for c in plan}), 6)
        self.assertEqual(len({report.method(c) for c in plan}), 6)
        self.assertEqual({(c["python_mode"], c["reply_access"]) for c in plan if c["backend"] == "rpp"},
                         {("sync", "bytes"), ("sync", "view"), ("async", "bytes"), ("async", "view")})

    def test_borrow_only_has_no_copy_control(self):
        plan = self.plan("--profile", "medium", "--native-borrow")
        self.assertEqual({case.get("python_mode") for case in plan if case["backend"] == "rpp"},
                         {"sync", "native-borrow"})

    def test_native_experiments_have_separate_paths_and_report_columns(self):
        plan = self.plan("--profile", "medium", "--native-python", "--include-python-view")
        self.assertEqual(len(plan), 6)
        self.assertEqual(len({case["directory"] for case in plan}), len(plan))
        self.assertEqual(len({report.method(case) for case in plan}), len(plan))
        self.assertEqual({case.get("python_mode") for case in plan if case["backend"] == "rpp"},
                         {"sync", "native-copy", "native-borrow"})

    def test_transport_comparison_keeps_one_rpc_baseline(self):
        plan = self.plan("--ros-transport", "tcp", "shm")
        self.assertEqual(len(plan), 5)
        self.assertEqual(len({report.method(c) for c in plan}), 5)
        self.assertEqual(len({c["directory"] for c in plan}), 5)
        self.assertEqual(sum(c["backend"] == "rpp" for c in plan), 1)
        for protocol in ("service", "topics"):
            self.assertEqual({c["ros_transport"] for c in plan if c["protocol"] == protocol},
                             {"tcp", "shm"})
        native = self.plan("--case", "cpp_native", "--ros-transport", "tcp", "shm")
        self.assertEqual(len(native), 3)
        self.assertFalse(any("ros_transport" in c for c in native))

    def test_expired_slots_are_skipped(self):
        with patch.object(measurement.time, "monotonic_ns", side_effect=[0, 0, 3500000, 4000000]):
            schedule = measurement.Schedule({"rate_hz": 1000}, 0.004, True, 1)
            for delay in schedule.releases():
                self.assertEqual(delay, 0)
                schedule.complete(schedule.due, schedule.due, True)
            rows, timing = schedule.result()
        self.assertEqual([row[-1] for row in rows], [0, 2])
        self.assertEqual(timing["attempts"], 2)

    def test_async_window_awaits_each_reply(self):
        calls = []

        async def exchange(sequence):
            calls.append(sequence)
            await asyncio.sleep(0)
            return True

        rows, timing = asyncio.run(measurement.async_window(
            {"rate_hz": 1000}, exchange, 0.02, record=True, sequence_start=1))
        self.assertTrue(calls)
        self.assertEqual(calls, list(range(1, timing["attempts"] + 1)))
        self.assertEqual([row[0] for row in rows], calls)
        self.assertEqual(len(rows) + sum(row[-1] for row in rows) + timing["trailing_missed"], 20)
