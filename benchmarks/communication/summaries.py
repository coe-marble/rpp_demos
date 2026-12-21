"""Reduce endpoint traces without changing any input files."""

import csv
import json
import math
from statistics import median

from measurement import slot_count


def percentile(sorted_values, fraction):
    if not sorted_values:
        return None
    return sorted_values[max(0, math.ceil(len(sorted_values) * fraction) - 1)]


def distribution(values):
    values.sort()
    mean = math.fsum(values) / len(values) if values else None
    squared_deviations = math.fsum((value - mean) ** 2 for value in values)
    return {"samples": len(values), "min_us": values[0] if values else None,
            "mean_us": mean,
            "stddev_us": math.sqrt(squared_deviations / (len(values) - 1)) if len(values) > 1 else None,
            "p50_us": percentile(values, 0.5), "p95_us": percentile(values, 0.95),
            "p99_us": percentile(values, 0.99), "p999_us": percentile(values, 0.999),
            "max_us": values[-1] if values else None}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def protocol(config):
    if "protocol" in config:
        return config["protocol"]
    if config["backend"] == "ros2":
        return "topics"
    return "direct" if config["placement"] == "native" else "rpc"


def endpoint_cpu(cpu, config):
    """Split CPU only where the two process roles can be identified."""
    processes = cpu["processes"]
    cpu["process_count"] = len(processes) if cpu["complete"] else None
    expected = 1 if config["placement"] == "native" else 2
    if cpu["process_count"] != expected:
        cpu.update(cpu_s=None, percent_one_core=None, note="Unexpected or unstable endpoint process set")
    cpu["low_resolution"] = (cpu["cpu_s"] is not None
                             and cpu["cpu_s"] < 10 * cpu.get("resolution_s", 0))
    if cpu["process_count"] != 2 or expected != 2:
        return
    sender_pid = cpu.get("sender_pid")
    if sender_pid is None:
        # Old RPP hosts were children of the sender. Old ROS workers were
        # siblings, distinguishable only for mixed-language pairs.
        if config["backend"] == "rpp":
            candidates = [p for p in processes if any(q.get("parent_pid") == p["pid"] for q in processes)]
        elif config["sender"] != config["receiver"]:
            candidates = [p for p in processes
                          if p["command"].startswith("python") == (config["sender"] == "python")]
        else:
            return
        if len(candidates) != 1:
            return
        sender_pid = candidates[0]["pid"]
    for process in processes:
        key = "sender_s" if process["pid"] == sender_pid else "receiver_s"
        cpu[key] = process["cpu_s"]


def read_arrivals(directory, timing):
    arrivals = {}
    duplicates = out_of_order = latest = 0
    with (directory / "received.csv").open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            sequence = int(row["sequence"])
            received = int(row["received_ns"])
            if not 1 <= sequence <= timing["attempts"]:
                raise ValueError(f"Unpublished sequence {sequence} in {directory}")
            if received > timing["cutoff_ns"]:
                continue
            if sequence in arrivals:
                duplicates += 1
                continue
            if sequence < latest:
                out_of_order += 1
            latest = max(latest, sequence)
            arrivals[sequence] = received
    return arrivals, duplicates, out_of_order


def summarize(directory):
    config = read_json(directory / "config.json")
    timing = read_json(directory / "done.json")
    ready = read_json(directory / "ready.json")
    cpu = read_json(directory / "cpu.json")
    endpoint_cpu(cpu, config)
    version = config.get("version", 1)
    streaming = protocol(config) == "stream"
    if version >= 2 and any(config[key] != ready.get(key) for key in ("version", "protocol", "buffer_policy")):
        raise ValueError(f"Inconsistent worker metadata in {directory}")
    arrivals = {}
    duplicates = out_of_order = None
    if streaming:
        arrivals, duplicates, out_of_order = read_arrivals(directory, timing)
    # Legacy workers can finish early and add a phantom final slot at 30 Hz.
    # Preserve the measured timings, recompute only the exposure and slot count.
    rate = config["rate_hz"]
    period_ns = round(1e9 / rate)
    budget_ns = None if streaming else round(config["reply_timeout_s"] * 1e9)
    slots = slot_count(config["duration_s"], rate)
    source_elapsed = max(config["duration_s"], timing["elapsed_s"])
    elapsed = source_elapsed
    if streaming:
        elapsed = (timing["cutoff_ns"] - timing["begin_ns"]) / 1e9
    latencies, scheduled_latencies, latenesses = [], [], []
    recorded_misses = timing["trailing_missed"]
    attempts = timeouts = on_time = deadline_misses = 0
    with (directory / "samples.csv").open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            attempts += 1
            sequence = int(row["sequence"])
            if version >= 2 and sequence != attempts:
                raise ValueError(f"Nonconsecutive sender trace in {directory}")
            recorded_misses += int(row["missed_before"])
            start = int(row["start_ns"])
            due = int(row["scheduled_ns"])
            latenesses.append((start - due) / 1000)
            if streaming:
                if not int(row["ok"]):
                    raise ValueError(f"Stream send failed in {directory}")
                end = arrivals.get(sequence)
                if end is None:
                    continue
            else:
                if not int(row["ok"]):
                    timeouts += 1
                    deadline_misses += 1
                    continue
                end = int(row["end_ns"])
                if end - start > budget_ns:
                    deadline_misses += 1
            if end < start:
                raise ValueError(f"Arrival predates send in {directory}")
            latencies.append((end - start) / 1000)
            scheduled_latencies.append((end - due) / 1000)
            if end - due <= period_ns:
                on_time += 1
    if attempts != timing["attempts"] or attempts > slots:
        raise ValueError(f"Inconsistent attempt count in {directory}")
    if version >= 2 and (timing["scheduled_slots"] != slots or attempts + recorded_misses != slots):
        raise ValueError(f"Inconsistent schedule in {directory}")
    successful = len(latencies)
    legs = 1 if streaming else 2
    latency_key = "one_way" if streaming else "round_trip"
    result = {
        "case": config["case"], "backend": config["backend"], "profile": config["profile"],
        "repeat": config["repeat"], "sender": config["sender"], "receiver": config["receiver"],
        "placement": config["placement"], "payload_bytes": config["payload_bytes"],
        "serialized_message_bytes": ready["serialized_message_bytes"], "endpoint": ready,
        "version": version, "protocol": protocol(config), "buffer_policy": config.get("buffer_policy", "legacy"),
        "python_mode": config.get("python_mode"),
        "reply_access": config.get("reply_access"), "preflight_success": ready.get("preflight_success"),
        "requested_rate_hz": rate, "offered_hz": attempts / source_elapsed, "elapsed_s": elapsed,
        "source_elapsed_s": source_elapsed, "attempts": attempts, "scheduled_slots": slots,
        "successful": successful, "reply_timeouts": None if streaming else timeouts,
        "reply_deadline_misses": None if streaming else deadline_misses,
        "missing_by_cutoff": attempts - successful if streaming else None,
        "duplicates": duplicates, "out_of_order": out_of_order,
        "missed_schedule_slots": slots - attempts, "recorded_missed_slots": recorded_misses,
        "achieved_hz": successful / elapsed, "delivery_fraction": successful / attempts if attempts else None,
        "schedule_completion_fraction": successful / slots, "within_period": on_time,
        "within_period_fraction": on_time / slots, "late_deliveries": successful - on_time,
        latency_key: distribution(latencies), "scheduled_" + latency_key: distribution(scheduled_latencies),
        "send_lateness": distribution(latenesses),
        "application_bandwidth_Bps": successful * config["payload_bytes"] * legs / elapsed,
        "serialized_equivalent_bandwidth_Bps": successful * ready["serialized_message_bytes"] * legs / elapsed,
        "cpu": cpu,
        "configuration": {key: config.get(key) for key in (
            "case", "backend", "profile", "repeat", "sender", "receiver", "placement",
            "payload_bytes", "rate_hz", "duration_s", "warmup_s", "ros_qos", "ros_transport", "reliability",
            "tcp_non_blocking_send", "tcp_fairness", "tcp_buffer_bytes",
            "qos_depth", "reply_timeout_s", "startup_timeout_s", "watchdog_slack_s", "drain_s",
            "reply_access", "python_mode", "protocol", "buffer_policy", "version") if key in config},
    }
    result.update(cpu_costs(cpu, successful))
    return result


def cpu_costs(cpu, successes):
    def per_success(key):
        return cpu[key] * 1e6 / successes if successes and cpu.get(key) is not None else None

    return {"cpu_us_per_successful_exchange": per_success("cpu_s"),
            "sender_cpu_us_per_success": per_success("sender_s"),
            "receiver_cpu_us_per_success": per_success("receiver_s")}


def aggregate(runs):
    """Include all measured exposures, even those with no valid delivery."""
    if not runs:
        return None

    def total(key):
        if any(run[key] is None for run in runs):
            return None
        return sum(run[key] for run in runs)

    successful = total("successful")
    attempts = total("attempts")
    slots = total("scheduled_slots")
    elapsed = total("elapsed_s")
    latency_key = "one_way" if runs[0]["protocol"] == "stream" else "round_trip"
    distributions = [run[latency_key] for run in runs if run["successful"]]
    latency = {}
    if distributions:
        means = [item["mean_us"] for item in distributions]
        mean = math.fsum(item["mean_us"] * item["samples"] for item in distributions) / successful
        squared = math.fsum(
            (item["samples"] - 1) * (item["stddev_us"] or 0) ** 2
            + item["samples"] * (item["mean_us"] - mean) ** 2 for item in distributions)
        latency = {
            "mean_us": mean, "stddev_us": math.sqrt(squared / (successful - 1)) if successful > 1 else None,
            "min_run_mean_us": min(means), "max_run_mean_us": max(means),
            "median_run_p50_us": median(item["p50_us"] for item in distributions),
            "median_run_p99_us": median(item["p99_us"] for item in distributions),
            "max_us": max(item["max_us"] for item in distributions),
        }
    cpu = {}
    for key in ("cpu_s", "sender_s", "receiver_s", "sample_window_s"):
        values = [run["cpu"].get(key) for run in runs]
        cpu[key] = sum(values) if None not in values else None
    cpu["percent_one_core"] = (cpu["cpu_s"] * 100 / cpu["sample_window_s"]
                               if cpu["cpu_s"] is not None and cpu["sample_window_s"] else None)
    combined = {key: total(key) for key in (
        "successful", "attempts", "scheduled_slots", "elapsed_s", "source_elapsed_s",
        "reply_timeouts", "reply_deadline_misses", "missed_schedule_slots", "within_period",
        "late_deliveries", "missing_by_cutoff", "duplicates", "out_of_order")}
    combined.update({
        "measured_runs": len(runs), "zero_delivery_runs": len(runs) - len(distributions),
        "failed_probes": sum(run["preflight_success"] is False for run in runs),
        "low_cpu_resolution_runs": sum(run["cpu"]["low_resolution"] for run in runs),
        "offered_hz": attempts / total("source_elapsed_s"), "achieved_hz": successful / elapsed,
        "schedule_completion_fraction": successful / slots, "within_period_fraction": total("within_period") / slots,
        "delivery_fraction": successful / attempts if attempts else None,
        latency_key: latency, "cpu": cpu, **cpu_costs(cpu, successful),
    })
    for metric in ("application_bandwidth_Bps", "serialized_equivalent_bandwidth_Bps"):
        combined[metric] = math.fsum(run[metric] * run["elapsed_s"] for run in runs) / elapsed
    return combined
