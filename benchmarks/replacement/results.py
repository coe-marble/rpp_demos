"""Compute continuity and timing from recorded release grids and lifecycle events."""

from collections import defaultdict
import json
import math
from statistics import median


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def percentile(values, fraction):
    if not values:
        return None
    return sorted(values)[math.ceil(len(values) * fraction) - 1]


def release_stats(trace, slot, period, start, end):
    """Charge each scheduled release once, even if its call never started."""
    def count_before(stamp):
        return (stamp - trace["start_ns"] + period - 1) // period

    scheduled = count_before(end) - count_before(start)
    rows = [r for r in trace[slot] if start <= r["due_ns"] < end]
    valid = [r for r in rows if r["output"] is not None]
    late = sum(r["end_ns"] > r["due_ns"] + period for r in valid)
    elapsed = [r["end_ns"] - r["start_ns"] for r in valid]
    gaps = [b["end_ns"] - a["end_ns"] for a, b in zip(valid, valid[1:])]
    return {
        "scheduled": scheduled, "completed": len(valid), "expired": scheduled - len(rows),
        "paused": sum(r["paused"] for r in rows), "invalid": len(rows) - len(valid),
        "late": late, "deadline_misses": scheduled - len(valid) + late,
        "max_gap_ns": max(gaps, default=None), "call_p50_ns": percentile(elapsed, 0.5),
        "call_p99_ns": percentile(elapsed, 0.99),
        "response_p99_ns": percentile([r["end_ns"] - r["due_ns"] for r in valid], 0.99),
    }


def lane_stats(trace, slot, period):
    begin, request = trace["start_ns"], trace["request_ns"]
    resume, end = trace["resume_ns"], trace["cutoff_ns"]
    return {
        "all": release_stats(trace, slot, period, begin, end),
        "before": release_stats(trace, slot, period, begin, request),
        "during": release_stats(trace, slot, period, request, resume),
        "after": release_stats(trace, slot, period, resume, end),
    }


def check_lifecycle(case, trace, problems):
    old = trace["before"]["source"]
    entries = trace["after"]
    source = entries.get("source")
    if case != "external_loss" and source is None:
        problems.append("Source registration unexpectedly disappeared")
        return
    owners = [name for name, row in entries.items() if row["callable"]]
    if not trace["sibling_unchanged"]:
        problems.append("Sibling identity or state changed")
    if case == "incompatible":
        attempt = trace["phases"]["admit"]
        if (attempt["success"] or "Expected component type" not in attempt["message"]
                or set(entries) != {"source"}):
            problems.append("Expected type rejection at admission")
    if case == "activation_failure":
        failed = trace.get("at_failure", {})
        attempt = trace["phases"]["activate_candidate"]
        if attempt["success"] or "Injected activation failure" not in attempt["message"]:
            problems.append("Activation fault was not observed")
        if (failed.get("source", {}).get("state") != "inactive"
                or failed.get("candidate", {}).get("state") != "error"
                or any(row["callable"] for row in failed.values())):
            problems.append("Unexpected slot state after failed activation")
    if case == "external_loss":
        if not trace["rpc_failed"]:
            problems.append("External host unexpectedly replied")
        phases = trace["phases"]
        stopped = phases.get("stop_lost_host", {}).get("success", False)
        unloaded = phases.get("unload_lost_host", {}).get("success", False)
        if (source is None) != unloaded:
            problems.append("Source instance does not match host unload result")
        if trace.get("recovered"):
            if not (stopped or unloaded):
                problems.append("Recovered without stopping or releasing the source")
            if not phases.get("recover_native", {}).get("success"):
                problems.append("Missing successful native fallback activation")
            if entries.get("candidate", {}).get("id") != trace["before"]["candidate"]["id"]:
                problems.append("Prepared fallback instance changed")
    if case == "composite":
        for tree in (old, source):
            if len(tree["children"]) != 2 or any(c["state"] != "active" for c in tree["children"]):
                problems.append("Incomplete active subtree")
        if {c["id"] for c in old["children"]} & {c["id"] for c in source["children"]}:
            problems.append("Reload retained a child instance")
    if case == "in_flight":
        reload = trace["phases"]["reload"]
        if not (reload["start_ns"] <= trace["drain_observed_ns"]
                <= trace["held_call_finished_ns"] <= reload["end_ns"]):
            problems.append("Did not observe draining across the held call")
        if trace["admitted_during_drain"]:
            problems.append("Outgoing ID admitted a second call during drain")
    if case == "inactive":
        if owners or old["state"] != "inactive" or source["state"] != "inactive":
            problems.append("Inactive rebuild changed activation state")
        if old["id"] == source["id"]:
            problems.append("Inactive rebuild kept the same UUID")
        return
    if not trace.get("recovered", True):
        problems.append("Service unrecovered at end of observation")
        return
    switched = case in ("cpp_to_python", "python_to_cpp", "stateful_cold",
                        "stateful_warm", "external_loss")
    expected = "candidate" if switched else "source"
    if owners != [expected] or entries[expected]["state"] != "active":
        problems.append(f"Expected exclusive ownership by {expected}, found {owners}")
        return
    incumbent = case in ("reference", "incompatible", "activation_failure")
    if (entries[expected]["id"] == old["id"]) != incumbent or trace["old_id_admitted"] != incumbent:
        problems.append("Unexpected instance identity or old-ID admission")


def check_outputs(rows, initial, name, problems):
    # All coefficients and inputs are exactly representable in binary64.
    if any(row["output"] != 0.5 + initial + index * 0.125
           for index, row in enumerate(rows, 1)):
        problems.append(f"Unexpected {name} PI output sequence")


def summarize_cycle(config, trace):
    case, period = config["case"], config["period_ns"]
    problems = []
    check_lifecycle(case, trace, problems)
    durations = {name: phase["end_ns"] - phase["start_ns"]
                 for name, phase in trace["phases"].items()}
    row = {
        "issues": problems, "phases_ns": durations,
        "operation_ns": trace["decision_ns"] - trace["request_ns"],
        "capture_ns": trace.get("capture_ns"), "recovered": trace.get("recovered"),
        "sibling": lane_stats(trace, "sibling", period),
    }
    sibling = [r for r in trace["sibling"] if r["output"] is not None]
    check_outputs(sibling, trace["sibling_integral"], "sibling", problems)
    if row["sibling"]["all"]["invalid"] or not any(r["resumed"] for r in sibling):
        problems.append("Sibling lost service")
    if case == "inactive":
        return row

    row["target"] = lane_stats(trace, "target", period)
    old = [r for r in trace["target"] if not r["resumed"] and r["output"] is not None]
    new = [r for r in trace["target"] if r["resumed"] and r["output"] is not None]
    if not old:
        raise ValueError("Missing pre-request output")
    check_outputs(old, 0, "source", problems)
    previous = len(old) * 0.125
    if trace.get("captured", previous) != previous:
        problems.append("State capture differs from the last completed update")
    row["integral_before"] = previous
    row["valid_output_gap_ns"] = None
    row["request_to_output_ns"] = None
    row["recovery_to_output_ns"] = None
    if "fault_ns" in trace:
        row["fault_detection_ns"] = trace["decision_ns"] - trace["fault_ns"]
    if "recovered" in trace:
        row["recovery_actions_ns"] = trace["resume_ns"] - trace["decision_ns"]
    # A held call may complete after the request but before the replacement.
    # Keep both gaps so the delay in the outgoing call remains visible.
    prior = [r for r in old if r["end_ns"] <= trace["request_ns"]]
    subsequent = [r for r in old + new if r["end_ns"] > trace["request_ns"]]
    if prior and subsequent:
        row["gap_at_request_ns"] = subsequent[0]["end_ns"] - prior[-1]["end_ns"]
    if not new:
        row["gap_lower_bound_ns"] = trace["cutoff_ns"] - old[-1]["end_ns"]
        if "recovered" in trace:
            row["recovery_lower_bound_ns"] = trace["cutoff_ns"] - trace["decision_ns"]
        problems.append("No valid output observed after the operation")
        return row

    # Compare identical logical steps. Expired releases do not advance the PI.
    reset = case in ("active", "composite", "stateful_cold", "in_flight")
    check_outputs(new, 0 if reset else previous, "post-request", problems)
    first, last = new[0], old[-1]
    if case in ("reference", "incompatible") and prior and subsequent:
        # The incumbent can keep producing outputs throughout admission.
        first, last = subsequent[0], prior[-1]
    row["valid_output_gap_ns"] = first["end_ns"] - last["end_ns"]
    row["gap_excess_ns"] = max(0, row["valid_output_gap_ns"] - period)
    row["request_to_output_ns"] = first["end_ns"] - trace["request_ns"]
    if trace.get("recovered"):
        row["recovery_to_output_ns"] = first["end_ns"] - trace["decision_ns"]
    if "fault_ns" in trace:
        row["fault_to_output_ns"] = first["end_ns"] - trace["fault_ns"]
    row["output_jump"] = first["output"] - last["output"]
    row["first_output_error"] = new[0]["output"] - (0.5 + previous + 0.125)
    if "final_integral" in trace:
        # Sampling state after stopping avoids inserting an extra RPC into the gap.
        restored = trace["final_integral"] - len(new) * 0.125
        row["integral_restored"] = restored
        row["state_preserved"] = restored == previous
        if restored != (0 if reset else previous):
            problems.append("Unexpected integral after the operation")
    return row


def summarize(directory, worker_error=None):
    config = read_json(directory / "config.json")
    memory = [json.loads(line) for line in (directory / "memory.jsonl").read_text().splitlines()]
    issues = [worker_error] if worker_error else []
    cycles = []
    for cycle in range(1, config["cycles"] + 1):
        if not (directory / f"{cycle}.json").is_file():
            issues.append(f"Only {len(cycles)} of {config['cycles']} cycles recorded")
            break
        row = summarize_cycle(config, read_json(directory / f"{cycle}.json"))
        row["cycle"] = cycle
        cycles.append(row)
        issues.extend(f"Cycle {cycle} - {problem}" for problem in row["issues"])
    if config["case"] == "external_loss" and not (directory / "exited.pid").is_file():
        issues.append("No Python host exit marker")
    close = (read_json(directory / "close.json") if (directory / "close.json").is_file()
             else {"success": False, "message": "No shutdown result"})
    if not close["success"]:
        issues.append("Shutdown failed - " + close["message"])
    rss = [entry["worker_rss_kib"] for entry in memory]
    comparable = (config["case"] != "external_loss" and len(rss) == config["cycles"] + 1
                  and None not in rss)
    return {
        "run": directory.name, "case": config["case"], "load_percent": config["load_percent"],
        "cycles": cycles, "issues": issues, "close": close,
        "rss_growth_kib": rss[-1] - rss[0] if comparable else None,
        "rss_growth_after_first_kib": rss[-1] - rss[1] if comparable and len(rss) > 2 else None,
    }


def typical(rows, value):
    observed = [value(row) for row in rows]
    available = [item for item in observed if item is not None]
    return median(available) if available else None


def milliseconds(value):
    return f"{value / 1e6:.3f}" if value is not None else "—"


def comparison_table(groups):
    lines = [
        "## Setup and execution cost", "",
        "Times are in ms. Load and configure refer to the fresh candidate or inactive rebuild. "
        "Call times are medians of cycle medians. Sibling Δ compares the median cycle p99 "
        "release-to-completion latency with the same-load reference. Positive values mean slower. "
        "Maximum gap includes delayed outgoing calls.", "",
        "| Case | Load % | Load | Configure | Call before | Call after | Max target gap | "
        "Sibling Δ | Max absolute first command error |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    cycles = {key: [row for run in runs for row in run["cycles"]] for key, runs in groups.items()}
    sibling = {key: typical(rows, lambda r: r["sibling"]["all"]["response_p99_ns"])
               for key, rows in cycles.items()}
    for (name, load), rows in sorted(cycles.items()):
        baseline = sibling.get(("reference", load))
        observed = sibling[name, load]
        delta = observed - baseline if observed is not None and baseline is not None else None
        setup = "source" if name == "inactive" else "candidate"
        timings = [typical(rows, lambda r: r["phases_ns"].get(f"{phase}_{setup}"))
                   for phase in ("load", "configure")]
        target = [r["target"] for r in rows if "target" in r]
        timings.extend(typical(target, lambda t: t[side]["call_p50_ns"])
                       for side in ("before", "after"))
        gaps = [t["all"]["max_gap_ns"] for t in target if t["all"]["max_gap_ns"] is not None]
        errors = [abs(r["first_output_error"]) for r in rows if "first_output_error" in r]
        timings.extend([max(gaps, default=None), delta])
        fields = [name, load, *map(milliseconds, timings), max(errors, default="—")]
        lines.append("| " + " | ".join(map(str, fields)) + " |")
    return lines


def write_report(output, results, failures):
    groups = defaultdict(list)
    for result in results:
        groups[(result["case"], result["load_percent"])].append(result)
    lines = [
        "# Replacement in simulation", "",
        "Times are medians in ms across recorded cycles. Misses include expired, invalid "
        "and late releases. RSS is median worker growth in KiB after the first cycle. "
        "Dashes indicate unavailable measurements. Flagged runs remain in the table.", "",
        "| Case | Load % | Cycles | Operation | Output gap | Request to output | "
        "Recovery to output | Target misses | Sibling misses | State kept | RSS Δ | Flagged runs |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for (name, load), runs in sorted(groups.items()):
        rows = [cycle for run in runs for cycle in run["cycles"]]

        def timing(key):
            return milliseconds(typical(rows, lambda row: row.get(key)))

        def misses(slot):
            measurements = [row[slot]["all"] for row in rows if slot in row]
            if not measurements:
                return "—"
            return (f"{sum(m['deadline_misses'] for m in measurements)}/"
                    f"{sum(m['scheduled'] for m in measurements)}")

        kept = [row["state_preserved"] for row in rows if "state_preserved" in row]
        growth = [run["rss_growth_after_first_kib"] for run in runs
                  if run["rss_growth_after_first_kib"] is not None]
        fields = [name, load, len(rows), timing("operation_ns"), timing("valid_output_gap_ns"),
                  timing("request_to_output_ns"), timing("recovery_to_output_ns"), misses("target"),
                  misses("sibling"), f"{sum(kept)}/{len(kept)}" if kept else "—",
                  median(growth) if growth else "—", sum(bool(run["issues"]) for run in runs)]
        lines.append("| " + " | ".join(map(str, fields)) + " |")
    lines.extend(["", *comparison_table(groups), "", "## Failures and incomplete observations", ""])
    for item in failures:
        lines.append(f"- {item['run']} — {item['error']}")
    if not failures:
        lines.append("None recorded.")
    (output / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
