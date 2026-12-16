"""Validate all measured batches and summarize independent worker repetitions."""

import json
import math
from statistics import median

from matrix import CASES


MASK = (1 << 64) - 1
PHASES = ("construct", "configure", "activate", "deactivate", "cleanup", "close_destroy")
COMPARISONS = (
    ("plain", "virtual"),
    ("virtual", "pluginlib"),
    ("pluginlib", "rpp_direct"),
    ("rpp_direct", "rpp_guarded_single"),
    ("rpp_guarded_single", "rpp_guarded_concurrent"),
    ("cpp_flat", "cpp_grouped"),
    ("python_flat", "python_grouped"),
)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def advance(value, stages):
    """Apply the reference transform in logarithmic time by squaring affine maps."""
    multiplier, offset = 6364136223846793005, 1442695040888963407
    while stages:
        if stages & 1:
            value = (multiplier * value + offset) & MASK
        offset = ((multiplier + 1) * offset) & MASK
        multiplier = (multiplier * multiplier) & MASK
        stages >>= 1
    return value


def summarize(directory):
    config = read_json(directory / "config.json")
    rows = read_json(directory / "samples.json")
    if len(rows) != config["batches"]:
        raise ValueError(f"Expected {config['batches']} batches, got {len(rows)}")
    expected = config["seed_value"]
    batch = config["batch_size"]
    for index, row in enumerate(rows):
        expected = advance(expected, config["stages"] * batch)
        if row["value"] != expected:
            raise ValueError(f"Wrong result at batch {index}, expected {expected}")
        if row["elapsed_ns"] <= 0:
            raise ValueError("Batch duration below clock resolution, increase --batch-size")
    if read_json(directory / "done.json")["value"] != expected:
        raise ValueError("Final worker checksum differs from the measured trace")

    cpu = read_json(directory / "cpu.json")
    if not cpu["complete"]:
        raise ValueError("Worker process tree changed while measuring")
    memory = read_json(directory / "memory.json")["done"]
    if config["rpc_calls"] and cpu["process_count"] < 2:
        raise ValueError("No external C++ process observed during mixed-language execution")
    elapsed = sorted(row["elapsed_ns"] for row in rows)
    calls = len(rows) * batch
    mean = sum(elapsed) / calls
    lifecycle = directory / "lifecycle.json"
    phases = read_json(lifecycle) if config["roots"] and config["language"] == "cpp" else {}
    if any(phase + "_ns" not in phases for phase in PHASES) and config["suite"] == "hierarchy":
        raise ValueError("Missing hierarchy lifecycle measurements")
    return {
        "case": config["case"], "repeat": config["repeat"], "calls": calls,
        "mean_ns": mean, "p50_batch_ns_per_call": median(elapsed) / batch,
        "p99_batch_ns_per_call": elapsed[math.ceil(0.99 * len(rows)) - 1] / batch,
        "ns_per_stage": mean / config["stages"], "calls_per_s": 1e9 / mean,
        "process_count": cpu["process_count"], "cpu_s": cpu["cpu_s"],
        "cpu_percent": cpu["percent_one_core"] if cpu["cpu_s"] >= 10 * cpu["resolution_s"] else None,
        "rss_mib": sum(row["rss_kib"] for row in memory) / 1024,
        "peak_rss_mib": memory[0]["peak_rss_kib"] / 1024 if len(memory) == 1 else None,
        "lifecycle": phases,
    }


def paired_results(grouped):
    """Only compare runs from the same randomized repetition, including after failures."""
    for baseline, candidate in COMPARISONS:
        if baseline not in grouped or candidate not in grouped:
            continue
        reference = {row["repeat"]: row["mean_ns"] for row in grouped[baseline]}
        for row in grouped[candidate]:
            repeat = row["repeat"]
            if repeat in reference:
                yield {"baseline": baseline, "candidate": candidate, "repeat": repeat,
                       "delta_ns": row["mean_ns"] - reference[repeat],
                       "ratio": row["mean_ns"] / reference[repeat]}


def write_report(output, plan, results, failures):
    """Show the planned denominator even when a run fails or is interrupted."""
    lines = [
        "# RPP execution benchmarks", "",
        f"{len(results)} of {len(plan)} runs completed and passed checksum validation. "
        f"{len(failures)} failed.", "",
        "Each cell is the median across completed repetitions. Mean time and throughput "
        "use the sum of timed batch intervals. P50 and p99 describe batch averages "
        "in ns per invocation. Use a batch of one for individual-call percentiles.", "",
        "CPU covers the worker process tree during the measurement handshake. CPU % "
        "is omitted if any run used fewer than ten CPU clock ticks. RSS sums resident memory at the "
        "end of measurement and may count shared pages more than once.", "",
    ]
    grouped = {case: [] for case in CASES if any(row["case"] == case for row in plan)}
    for result in results:
        grouped[result["case"]].append(result)

    pairs = list(paired_results(grouped))
    if pairs:
        lines.extend([
            "## Paired comparisons", "",
            "Positive differences mean the candidate took longer. Ratios divide candidate "
            "time by baseline time. Only matching repetitions contribute.", "",
            "| Baseline | Candidate | Pairs | Median difference (ns) | Range (ns) | Median ratio |",
            "| --- | --- | ---: | ---: | ---: | ---: |",
        ])
        for baseline, candidate in COMPARISONS:
            rows = [p for p in pairs if p["baseline"] == baseline and p["candidate"] == candidate]
            if not rows:
                continue
            differences = [row["delta_ns"] for row in rows]
            ratio = median(row["ratio"] for row in rows)
            lines.append(f"| {baseline} | {candidate} | {len(rows)} | {median(differences):+.2f} "
                         f"| {min(differences):+.2f} to {max(differences):+.2f} | {ratio:.3f} |")
        lines.append("")

    for suite, title in (("native", "Native dispatch"), ("hierarchy", "Component hierarchy"),
                         ("language", "Five-stage pipelines")):
        selected = [name for name in grouped if CASES[name].suite == suite]
        if not selected:
            continue
        lines.extend([
            f"## {title}", "",
            "| Case | Runs | Stages | Batch | Mean ns | P50 | P99 | ns/stage | Calls/s | CPU % | RSS MiB | Processes |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for name in selected:
            rows = grouped[name]
            planned = [row for row in plan if row["case"] == name]
            config = planned[0]
            cells = [name, f"{len(rows)}/{len(planned)}", str(config["stages"]),
                     str(config["batch_size"])]
            for key in ("mean_ns", "p50_batch_ns_per_call", "p99_batch_ns_per_call",
                        "ns_per_stage", "calls_per_s", "cpu_percent", "rss_mib"):
                values = [row[key] for row in rows]
                cells.append(f"{median(values):,.2f}" if values and None not in values else "—")
            cells.append(", ".join(str(n) for n in sorted({r["process_count"] for r in rows})) or "—")
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
        if suite == "native":
            lines.extend(["ROS includes one publication and an executor callback. "
                          "The concurrent guard has one uncontended caller.", ""])
        if suite == "language":
            lines.extend(["The matched split is `python_flat` (three RPCs) and "
                          "`python_grouped` (one RPC). Both perform two Python and "
                          "three C++ transforms per invocation.", ""])
        if suite == "hierarchy":
            lines.extend([
                "### Script lifecycle", "",
                "Times are in milliseconds. Peak RSS is the worker high-water mark "
                "through measurement. Depth counts component levels below the script. "
                "Fanout counts children of a component and excludes the script.", "",
                "| Case | Depth | Fanout | Construct | Configure | Activate | Deactivate | Cleanup | Close + destroy | Peak MiB |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ])
            for name in selected:
                rows = grouped[name]
                case = CASES[name]
                cells = [name, str(case.depth), str(case.fanout)]
                for phase in PHASES:
                    times = [r["lifecycle"][phase + "_ns"] / 1e6 for r in rows]
                    cells.append(f"{median(times):.4f}" if times else "—")
                peaks = [r["peak_rss_mib"] for r in rows if r["peak_rss_mib"] is not None]
                cells.append(f"{median(peaks):.2f}" if peaks else "—")
                lines.append("| " + " | ".join(cells) + " |")
            lines.append("")

    if failures:
        lines.extend(["## Failed runs", ""])
        lines.extend(f"- {row['case']} #{row['repeat']} — {row['error']}" for row in failures)
    (output / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (output / "comparisons.json").write_text(
        json.dumps(pairs, indent=2, allow_nan=False), encoding="utf-8")
    (output / "summary.json").write_text(
        json.dumps(results, indent=2, allow_nan=False), encoding="utf-8")
