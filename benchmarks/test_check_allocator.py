"""Offline checks for allocator experiment pairing and report calculations."""

import contextlib
import csv
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import check_allocator


class AllocatorComparison(unittest.TestCase):
    def test_compare_paired_launches_and_repeated_bursts(self):
        launches = []

        def run(command, *, env, check):
            self.assertTrue(check)
            self.assertNotIn("MALLOC_MMAP_THRESHOLD_", env)
            self.assertNotIn("MALLOC_TRIM_THRESHOLD_", env)
            if "--worker" not in command:
                return
            self.assertEqual(command[command.index("--bursts") + 1], "3")
            path = command[-1]
            launches.append(path.name)
            tuned = "rpp_py.allocator" in command
            self.assertEqual(tuned, path.stem.endswith("tuned"))
            rows = []
            for index, phase in enumerate(["before", "burst", "burst", "burst", "after"]):
                latency = [10, 100, 800, 200, 20][index]
                if tuned:
                    latency = [11, 150, 100, 90, 16][index]
                rows.append(dict(receiver=command[-3], mode=command[-2], phase=phase, p50_us=latency,
                                 p95_us=2 * latency, client_cpu_us=latency,
                                 client_rss_mib=80 + index * (3 if tuned else 1), server_rss_mib=60))
            path.write_text(json.dumps(rows))

        with tempfile.TemporaryDirectory() as directory:
            argv = ["check_allocator.py", "--root", directory, "--repeats", "2", "--bursts", "3"]
            with patch.object(sys, "argv", argv), patch.object(check_allocator.subprocess, "run", run), \
                    patch.dict(check_allocator.os.environ, {"MALLOC_MMAP_THRESHOLD_": "1",
                               "MALLOC_TRIM_THRESHOLD_": "2", "GLIBC_TUNABLES": "", "LD_PRELOAD": ""}), \
                    contextlib.redirect_stdout(io.StringIO()):
                check_allocator.main()
            self.assertEqual(len(launches), 24)
            self.assertTrue(launches[0].endswith("default.json"))
            self.assertTrue(launches[12].endswith("tuned.json"))
            output = Path(directory) / "allocator-check"
            with (output / "summary.csv").open() as stream:
                self.assertEqual(len(list(csv.DictReader(stream))), 120)
            report = (output / "comparison.md").read_text()
            self.assertIn("+10.0% / -20.0%", report)
            self.assertIn("-50.0% | -50.0%", report)
            self.assertIn("+4.0 / +12.0", report)
