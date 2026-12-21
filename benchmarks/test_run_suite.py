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
            try:
                run_suite.main()
            except SystemExit as stopped:
                return steps, stopped.code
        return steps, 0

    def test_single_phase_starts_without_quick_or_initial_cooldown(self):
        with patch.object(run_suite.time, "sleep") as sleep:
            steps, status = self.launch("communication", "--from", "D1", "--through", "D1",
                                        "--repeats", "1", "--cooldown", "60", failures={})
        self.assertEqual(status, 0)
        self.assertEqual(steps, ["setup", "D1-general"])
        self.assertNotIn("--native-python", self.commands["setup"])
        sleep.assert_not_called()

    def test_default_d5_compares_native_copy_and_borrow(self):
        _, status = self.launch("communication", "--from", "D5", "--through", "D5", failures={})
        self.assertEqual(status, 0)
        self.assertIn("--native-python", self.commands["setup"])
        self.assertIn("--native-python", self.commands["D5-python"])
        self.assertNotIn("--native-borrow", self.commands["D5-python"])
        self.assertNotIn("rpp_py.allocator", self.commands["D5-python"])

    def test_tcp_fairness_is_standalone_and_checks_limits_before_setup(self):
        with patch.object(run_suite.fastdds_profiles, "tcp_buffer_limits",
                          return_value={"rmem_max": 212992, "wmem_max": 4194304}):
            steps, status = self.launch("communication", "--tcp-fairness", failures={})
        self.assertEqual(status, 2)
        self.assertEqual(steps, [])
        self.assertFalse(self.output.exists())
        with patch.object(run_suite.fastdds_profiles, "tcp_buffer_limits",
                          return_value={"rmem_max": 4194304, "wmem_max": 4194304}):
            steps, status = self.launch("communication", "--tcp-fairness", failures={})
        self.assertEqual(status, 0)
        self.assertEqual(steps, ["setup", "tcp-fairness"])
        command = self.commands["tcp-fairness"]
        self.assertIn("--tcp-fairness", command)
        self.assertIn("tcp", command)
        self.assertNotIn("shm", command)
        self.assertNotIn("--native-python", self.commands["setup"])

    def test_master_forwards_native_default_and_opt_out(self):
        _, status = self.launch("all", failures={})
        self.assertEqual(status, 0)
        self.assertIn("--native-python", self.commands["communication"])
        _, status = self.launch("all", "--no-native-python", failures={})
        self.assertEqual(status, 0)
        self.assertIn("--no-native-python", self.commands["communication"])

    def test_d5_opt_out_skips_native_setup_and_both_modes(self):
        _, status = self.launch("communication", "--from", "D5", "--through", "D5",
                                "--no-native-python", failures={})
        self.assertEqual(status, 0)
        self.assertNotIn("--native-python", self.commands["setup"])
        self.assertNotIn("--native-python", self.commands["D5-python"])
        self.assertNotIn("--native-borrow", self.commands["D5-python"])

    def test_native_and_allocator_options_follow_d5(self):
        options = ("--from", "D5", "--through", "D5", "--native-python", "--large-payload-allocator")
        steps, status = self.launch("communication", *options, failures={})
        self.assertEqual(status, 0)
        self.assertIn("--native-python", self.commands["setup"])
        self.assertNotIn("rpp_py.allocator", self.commands["setup"])
        self.assertIn("rpp_py.allocator", self.commands["D5-python"])
        self.assertIn("--native-python", self.commands["D5-python"])
        steps, status = self.launch("all", *options, failures={})
        self.assertEqual(status, 0)
        self.assertIn("--native-python", self.commands["communication"])
        self.assertIn("--large-payload-allocator", self.commands["communication"])

    def test_quick_only_runs_one_check_without_full_phases(self):
        steps, status = self.launch("communication", "--quick-only", failures={})
        self.assertEqual(status, 0)
        self.assertEqual(steps, ["setup", "quick"])
        self.assertNotIn("--native-python", self.commands["setup"])
        command = self.commands["quick"]
        self.assertEqual(command[command.index("--repeats") + 1], "1")

    def test_failed_phase_does_not_cancel_later_measurements(self):
        steps, status = self.launch("communication", failures={"D1-general": 1})
        self.assertEqual(steps, ["setup", "check-python-view", "D1-general", "D2-payload",
                                 "D3-frequency", "D4-allocation", "D5-python", "D6-streaming"])
        for phase in steps[2:]:
            command = self.commands[phase]
            index = command.index("--ros-transport")
            self.assertEqual(command[index + 1:index + 3], ["tcp", "shm"])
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
        self.assertEqual(steps, ["setup", "check-python-view", "D4-allocation", "D6-streaming"])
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
