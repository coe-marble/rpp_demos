"""Offline accounting examples using synthetic release grids, independent of RPP."""

import unittest

from results import release_stats, summarize_cycle


def sample(due, value, *, resumed=False, paused=False, elapsed=2):
    return {"due_ns": due, "start_ns": due, "end_ns": due + elapsed,
            "output": value, "paused": paused, "resumed": resumed}


def switch_trace(warm):
    source = {"id": "old", "state": "active", "callable": True}
    candidate = {"id": "new", "state": "inactive", "callable": False}
    return {
        "start_ns": 10, "request_ns": 23, "decision_ns": 33, "resume_ns": 34, "cutoff_ns": 60,
        "before": {"source": source, "candidate": candidate},
        "after": {"source": dict(source, state="inactive", callable=False),
                  "candidate": dict(candidate, state="active", callable=True)},
        "sibling_unchanged": True, "old_id_admitted": False, "phases": {},
        "captured": 0.25, "final_integral": 0.5 if warm else 0.25, "sibling_integral": 0.0,
        "sibling": [sample(i * 10, 0.5 + 0.125 * i, resumed=i >= 4) for i in range(1, 6)],
        "target": [sample(10, 0.625), sample(20, 0.75), sample(30, None, paused=True),
                   sample(40, 0.875 if warm else 0.625, resumed=True),
                   sample(50, 1.0 if warm else 0.75, resumed=True)],
    }


class ReplacementAccounting(unittest.TestCase):
    def test_deadlines_charge_expired_unavailable_and_late_once(self):
        trace = {"start_ns": 10, "target": [
            sample(10, 0.625, elapsed=11), sample(30, None, paused=True),
            sample(40, None), sample(50, 0.75, elapsed=10),
        ]}
        stats = release_stats(trace, "target", 10, 10, 60)
        self.assertEqual(stats["scheduled"], 5)
        self.assertEqual(stats["expired"], 1)
        self.assertEqual(stats["invalid"], 2)
        self.assertEqual(stats["paused"], 1)
        self.assertEqual(stats["deadline_misses"], 4)

    def test_same_gap_different_state_continuity(self):
        for warm in (False, True):
            config = {"case": "stateful_warm" if warm else "stateful_cold", "period_ns": 10}
            result = summarize_cycle(config, switch_trace(warm))
            self.assertEqual(result["issues"], [])
            self.assertEqual(result["state_preserved"], warm)
            self.assertEqual(result["first_output_error"], 0 if warm else -0.25)
            self.assertEqual(result["valid_output_gap_ns"], 20)
            self.assertEqual(result["gap_excess_ns"], 10)
            self.assertEqual(result["request_to_output_ns"], 19)
            self.assertEqual(result["target"]["during"]["deadline_misses"], 1)
            self.assertEqual(result["sibling"]["all"]["deadline_misses"], 0)

    def test_confirmed_host_exit_allows_explicit_unload_and_fallback(self):
        trace = switch_trace(True)
        trace.update(recovered=True, rpc_failed=True, fault_ns=24)
        del trace["after"]["source"]
        trace["phases"] = {
            "stop_lost_host": {"start_ns": 33, "end_ns": 33, "success": False},
            "unload_lost_host": {"start_ns": 33, "end_ns": 34, "success": True},
            "recover_native": {"start_ns": 34, "end_ns": 34, "success": True},
        }
        config = {"case": "external_loss", "period_ns": 10}
        result = summarize_cycle(config, trace)
        self.assertEqual(result["issues"], [])
        self.assertTrue(result["state_preserved"])
        self.assertEqual(result["fault_to_output_ns"], 18)
        trace["phases"]["unload_lost_host"]["success"] = False
        self.assertTrue(summarize_cycle(config, trace)["issues"])

    def test_unrecovered_loss_is_censored(self):
        trace = switch_trace(True)
        trace.update(recovered=False, rpc_failed=True, fault_ns=24)
        trace["after"]["candidate"].update(state="inactive", callable=False)
        trace["target"][-2:] = [sample(due, None, resumed=True) for due in (40, 50)]
        result = summarize_cycle({"case": "external_loss", "period_ns": 10}, trace)
        self.assertTrue(result["issues"])
        self.assertIsNone(result["recovery_to_output_ns"])
        self.assertIsNone(result["valid_output_gap_ns"])
        self.assertEqual(result["gap_lower_bound_ns"], 38)
        self.assertEqual(result["recovery_lower_bound_ns"], 27)

    def test_failed_activation_and_explicit_recovery_are_distinct(self):
        trace = switch_trace(True)
        trace["at_failure"] = {"source": {"state": "inactive", "callable": False},
                               "candidate": {"state": "error", "callable": False}}
        trace["phases"]["activate_candidate"] = {
            "start_ns": 30, "end_ns": 33, "success": False, "message": "Injected activation failure"}
        trace.update(recovered=True, old_id_admitted=True)
        trace["after"] = trace["before"]
        result = summarize_cycle({"case": "activation_failure", "period_ns": 10}, trace)
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["operation_ns"], 10)
        self.assertEqual(result["recovery_actions_ns"], 1)
        self.assertEqual(result["recovery_to_output_ns"], 9)
