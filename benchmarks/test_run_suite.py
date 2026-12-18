"""Exercise failure handling without launching workers, setup or builds."""

from contextlib import nullcontext
import json
from pathlib import Path
import signal
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import run_suite


class SequenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.output = Path(directory.name) / "results"

    def launch(self, suite, *options, failures):
        steps = []
        self.commands = {}

        def fake_process(command, **kwargs):
            if "--output" in command:
                step = Path(command[command.index("--output") + 1]).name
            elif "-c" in command:
                step = "check-python-view"
            else:
                step = "setup"
            steps.append(step)
            self.commands[step] = command
            return nullcontext(SimpleNamespace(stdout=(), returncode=failures.get(step, 0)))

        argv = ["run_suite.py", suite, "--output", str(self.output), "--cooldown", "0", *options]
        with patch.object(sys, "argv", argv), patch.object(run_suite.subprocess, "Popen", fake_process):
            with self.assertRaises(SystemExit) as stopped:
                run_suite.main()
        return steps, stopped.exception.code

    def test_failed_phase_does_not_cancel_later_measurements(self):
        steps, status = self.launch("communication", failures={"D1-general": 1})
        self.assertEqual(steps, ["setup", "check-python-view", "quick", "D1-general", "D2-payload",
                                 "D3-frequency", "D4-allocation", "D5-python", "D6-streaming"])
        self.assertEqual(status, 1)
        failed = json.loads((self.output / "sequence_failures.json").read_text())
        self.assertEqual([item["step"] for item in failed], ["D1-general"])

    def test_master_continues_after_failed_communication(self):
        steps, status = self.launch("all", "--from", "D2", failures={"communication": 1})
        self.assertEqual(steps, ["communication", "costmap_buffers", "replacement"])
        command = self.commands["communication"]
        self.assertEqual(command[command.index("--from") + 1], "D2")
        self.assertEqual(command[command.index("--through") + 1], "D6")
        self.assertEqual(status, 1)

    def test_failed_dependency_skips_only_its_consumers(self):
        steps, status = self.launch("communication", "--from", "D4", failures={"check-python-view": 1})
        self.assertEqual(steps, ["setup", "check-python-view", "quick", "D4-allocation", "D6-streaming"])
        self.assertEqual(status, 1)

    def test_failed_setup_does_not_use_a_stale_install(self):
        steps, status = self.launch("communication", failures={"setup": 1})
        self.assertEqual(steps, ["setup"])
        self.assertEqual(status, 1)

    def test_operator_interrupt_stops_immediately(self):
        steps, status = self.launch("all", failures={"execution": -signal.SIGINT})
        self.assertEqual(steps, ["execution"])
        self.assertEqual(status, 130)


if __name__ == "__main__":
    unittest.main()
