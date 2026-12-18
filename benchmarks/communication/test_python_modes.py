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
