"""Check retry accounting with simulated endpoints."""

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import run
from report import aggregate_scenario, pair_results


class StartupRetries(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = {"directory": str(self.root / "case"), "topic": "/original", "repeat": 5,
                       "backend": "ros2", "protocol": "topics", "placement": "subprocess",
                       "case": "cpp_subprocess", "payload_bytes": 64, "rate_hz": 10000}
        self.args = SimpleNamespace(startup_retries=1)
        self.retries = []
        self.failures = []

    def collect(self):
        return run.collect_case(self.config, self.args, self.retries, self.failures)

    def test_retry_uses_fresh_endpoints_for_the_same_planned_repetition(self):
        success = {"successful": 42}
        with patch.object(run, "run_case", side_effect=[run.StartupTimeout("ready"), success]) as worker:
            self.assertEqual(self.collect(), success)
        retry = worker.call_args.args[0]
        self.assertEqual(retry["repeat"], self.config["repeat"])
        self.assertNotEqual(retry["topic"], self.config["topic"])
        self.assertNotEqual(retry["directory"], self.config["directory"])
        records = json.loads((self.root / "retries.json").read_text())
        self.assertEqual(records[0]["config"], self.config)
        self.assertEqual(records[0]["retry_directory"], retry["directory"])
        self.assertEqual(self.failures, [])
        groups = pair_results(self.root, [{"configuration": retry, **success}])
        entry, = groups[0]["methods"].values()
        self.assertEqual(entry["startup_timeouts"], 1)
        self.assertIsNone(entry["failure"])
        self.assertEqual(entry["result"]["successful"], 42)

    def test_exhaustion_counts_one_failed_repetition(self):
        with patch.object(run, "run_case", side_effect=run.StartupTimeout("ready")) as worker:
            self.assertIsNone(self.collect())
        self.assertEqual(worker.call_count, 2)
        self.assertEqual(len(self.failures), 1)
        self.assertEqual(self.failures[0]["config"], worker.call_args.args[0])
        (self.root / "failures.json").write_text(json.dumps(self.failures))
        group = aggregate_scenario(pair_results(self.root, []))
        entry, = group["methods"].values()
        self.assertEqual(entry["planned"], 1)
        self.assertEqual(entry["initial_startup_timeouts"], 1)
        self.assertEqual(entry["startup_timeouts"], 2)
        self.assertEqual(entry["failed_before_export"], 1)

    def test_measurement_timeout_is_never_retried(self):
        with patch.object(run, "run_case", side_effect=TimeoutError("done")) as worker:
            self.assertIsNone(self.collect())
        worker.assert_called_once()
        self.assertEqual(self.retries, [])
        self.assertEqual(len(self.failures), 1)

    def test_mutual_tcp_stall_preserves_evidence_without_restarting_workers(self):
        queues = [{"tx_bytes": 100, "rx_bytes": 200}, {"tx_bytes": 200, "rx_bytes": 100}]
        with patch.object(run, "await_phase", side_effect=TimeoutError("ready")), \
                patch.object(run.fastdds_profiles, "stalled_tcp_queues", return_value=queues):
            with self.assertRaises(run.StartupTimeout) as timeout:
                run.await_worker_phase(self.root / "ready.json", [], 1, 42000)
        evidence = json.loads((self.root / "tcp_stall.json").read_text())
        self.assertEqual(evidence, {"waiting_for": "ready.json", "queues": queues})
        with patch.object(run, "run_case", side_effect=timeout.exception) as worker:
            self.assertIsNone(self.collect())
        worker.assert_called_once()
        self.assertEqual(self.retries, [])
        self.assertTrue(self.failures[0]["startup_timeout"])
        self.assertIn("zero-window", self.failures[0]["error"])

    def test_zero_delivery_trace_is_retained_and_flagged(self):
        with patch.object(run, "run_case", return_value={"successful": 0}) as worker:
            self.assertEqual(self.collect()["successful"], 0)
        worker.assert_called_once()
        self.assertEqual(len(self.failures), 1)


if __name__ == "__main__":
    unittest.main()
