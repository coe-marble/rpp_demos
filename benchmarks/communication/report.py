"""Report reliable exchanges and one-way streams separately from raw evidence."""

import argparse
import csv
import html
import json
from pathlib import Path
from statistics import median

from fastdds_profiles import TCP_FAIRNESS_PROFILES
from measurement import write_json
from process_support import results_directory
from summaries import aggregate, protocol, read_json, summarize


def experiment(config):
    if protocol(config) == "stream":
        return "One-way streams"
    if config.get("ros_qos") == "sensor":
        return "Historical best-effort stop-and-wait echoes"
    if config["placement"] == "native":
        return "Single-process architectures"
    return "Reliable request/reply"


def method(config):
    kind = protocol(config)
    if kind == "direct":
        return "RPP direct"
    if kind == "rpc":
        label = "RPP RPC"
        if config.get("sender") == "python":
            label += " · " + config.get("python_mode", "sync")
        return label + (" · view" if config.get("reply_access") == "view" else "")
    label = {"topics": "topic echo", "service": "service", "stream": "stream"}[kind]
    qos = config.get("reliability", config.get("ros_qos", "unknown"))
    if config.get("ros_transport"):
        label += " · " + {"tcp": "TCP", "shm": "SHM 64 MiB"}[config["ros_transport"]]
        if "tcp_buffer_bytes" in config:
            size = config["tcp_buffer_bytes"]
            units = f"{size // 1024} KiB" if size < 1048576 else f"{size / 1048576:g} MiB"
            policy = "non-blocking" if config["tcp_non_blocking_send"] else "blocking"
            label += f" · {units} · {policy}"
        elif config.get("tcp_non_blocking_send"):
            label += " (non-blocking send)"
    return f"ROS {label} · {qos} · depth {config.get('qos_depth', '?')}"


def scenario_metadata(config):
    metadata = {key: config.get(key) for key in (
        "profile", "case", "repeat", "sender", "receiver", "placement", "payload_bytes",
        "duration_s", "warmup_s", "reply_timeout_s", "drain_s", "startup_timeout_s", "watchdog_slack_s")}
    metadata.update(requested_hz=config["rate_hz"], experiment=experiment(config),
                    version=config.get("version", 1), buffer_policy=config.get("buffer_policy", "legacy"))
    if config.get("tcp_fairness"):
        metadata["tcp_fairness"] = True
    return metadata


def pair_results(root, results):
    """Match only equivalent workloads and retain missing runs from the plan."""
    groups = {}

    def register(config, result=None, error=None, startup_timeout=False):
        metadata = scenario_metadata(config)
        key = tuple(metadata.values())
        group = groups.setdefault(key, {"scenario": metadata, "methods": {}})
        name = method(config)
        entry = group["methods"].setdefault(name, {"result": None, "failure": None, "startup_timeouts": 0})
        if startup_timeout:
            entry["startup_timeouts"] += 1
        if result is not None:
            if entry["result"] is not None:
                raise ValueError(f"Duplicate measurement for {name} in {metadata}")
            entry["result"] = result
        if error is not None:
            entry["failure"] = error

    if (root / "plan.json").exists():
        for config in read_json(root / "plan.json"):
            register(config)
    for result in results:
        register(result["configuration"], result=result)
    if (root / "retries.json").exists():
        # A retry belongs to the same repetition, even if it succeeded.
        for retry in read_json(root / "retries.json"):
            register(retry["config"], startup_timeout=True)
    if (root / "failures.json").exists():
        for failure in read_json(root / "failures.json"):
            if failure.get("config"):
                # Older runs recorded only the watchdog message.
                timeout = failure.get("startup_timeout",
                                      failure["error"] == "Benchmark watchdog waiting for ready.json")
                register(failure["config"], error=failure["error"], startup_timeout=timeout)
    return sorted(groups.values(), key=lambda group: (
        group["scenario"]["experiment"], group["scenario"]["payload_bytes"],
        group["scenario"]["requested_hz"], group["scenario"]["case"], group["scenario"]["repeat"]))


def aggregate_scenario(repetitions):
    scenario = dict(repetitions[0]["scenario"])
    scenario.pop("repeat")
    methods = {}
    for name in sorted({name for group in repetitions for name in group["methods"]}):
        entries = [group["methods"][name] for group in repetitions if name in group["methods"]]
        measured = [entry["result"] for entry in entries if entry["result"] is not None]
        methods[name] = {
            "planned": len(entries), "measured": len(measured),
            "initial_startup_timeouts": sum(entry["startup_timeouts"] > 0 for entry in entries),
            "startup_timeouts": sum(entry["startup_timeouts"] for entry in entries),
            "failed_before_export": sum(entry["failure"] is not None and entry["result"] is None
                                        for entry in entries),
            "result": aggregate(measured),
        }
    return {"scenario": scenario, "methods": methods}


def compact_sections(groups):
    workloads = {}
    for group in groups:
        meta = group["scenario"]
        workload = {key: value for key, value in meta.items()
                    if key not in ("case", "sender", "receiver", "placement", "repeat")}
        key = tuple(workload.values())
        section = workloads.setdefault(key, {"metadata": workload, "scenarios": {}})
        scenario_key = (meta["placement"], meta["sender"], meta["receiver"], meta["case"])
        section["scenarios"].setdefault(scenario_key, []).append(group)
    sections = list(workloads.values())
    for section in sections:
        section["scenarios"] = [sorted(repetitions, key=lambda group: group["scenario"]["repeat"])
                                for _, repetitions in sorted(section["scenarios"].items())]
    return sections


def metric(result, path):
    for key in path.split("."):
        if not isinstance(result, dict):
            return None
        result = result.get(key)
    return result


def number(value, scale=1, digits=2):
    return "—" if value is None else f"{value * scale:,.{digits}f}"


def status(entry):
    if not entry:
        return "Unplanned"
    result = entry["result"]
    if result is None:
        return "Failed" if entry["failure"] else "No export"
    if not result["successful"]:
        return "Zero deliveries"
    if entry["failure"]:
        return "Failed"
    if result["preflight_success"] is False:
        return "Missed probe"
    if result["reply_timeouts"] or result["missing_by_cutoff"]:
        return "Incomplete"
    if result["reply_deadline_misses"]:
        return "Over budget"
    return "Measured"


def metric_rows(group, columns, *, detailed=False):
    streaming = group["scenario"]["experiment"] == "One-way streams"
    latency = "one_way" if streaming else "round_trip"
    label = "age" if streaming else "RTT"
    entries = [group["methods"].get(name) for name in columns]
    results = [entry["result"] if entry else None for entry in entries]
    rows = []
    if detailed:
        rows.append(["Status", *(status(entry) for entry in entries)])
        rows.append(["Transport", *(metric(item, "endpoint.transport") or "—" for item in results)])
        rows.append(["RMW", *(metric(item, "endpoint.rmw") or "—" for item in results)])
        rows.append(["Preflight", *(str(item["preflight_success"]) if item else "—" for item in results)])
        if group["scenario"].get("tcp_fairness"):
            rows.append(["Socket check", *("Verified" if metric(item, "endpoint.tcp_buffers.verified")
                                            else "Unverified" for item in results)])
    else:
        rows.append(["Measured / planned", *(f"{entry['measured']} / {entry['planned']}" for entry in entries)])
        rows.append(["Initial startup timeouts", *(str(entry["initial_startup_timeouts"]) for entry in entries)])
        rows.append(["Failed before export", *(str(entry["failed_before_export"]) for entry in entries)])
    if any(entry and entry["startup_timeouts"] for entry in entries):
        rows.append(["All startup timeouts", *(str(entry["startup_timeouts"]) if entry else "—"
                                              for entry in entries)])

    def add(title, field, scale=1, digits=2):
        rows.append([title, *(number(metric(item, field), scale, digits) for item in results)])

    if not detailed:
        add("Zero-delivery runs", "zero_delivery_runs", digits=0)
        add("Missed probes", "failed_probes", digits=0)
    add("Offered · Hz", "offered_hz")
    add("Delivered · Hz", "achieved_hz")
    add("Delivered / attempted · %", "delivery_fraction", 100)
    add("Completed load · %", "schedule_completion_fraction", 100)
    add("Within one period · %", "within_period_fraction", 100)
    add("Skipped releases", "missed_schedule_slots", digits=0)
    if streaming:
        add("Missing by cutoff", "missing_by_cutoff", digits=0)
        add("Duplicates", "duplicates", digits=0)
        add("Out of order", "out_of_order", digits=0)
        add("Late arrivals", "late_deliveries", digits=0)
    else:
        add("Timeouts", "reply_timeouts", digits=0)
        add("Reply budget misses", "reply_deadline_misses", digits=0)
    add(f"Mean {label} · µs", latency + ".mean_us")
    if detailed:
        for field in ("stddev", "p50", "p95", "p99", "p999"):
            add(f"{field.replace('p999', 'p99.9')} {label} · µs", f"{latency}.{field}_us")
        add("Scheduled p99 · µs", f"scheduled_{latency}.p99_us")
        add("Scheduled max · µs", f"scheduled_{latency}.max_us")
        add("Standalone size · B", "serialized_message_bytes", digits=0)
        add("OS processes", "cpu.process_count", digits=0)
        add("Attempts", "attempts", digits=0)
        add("Delivered", "successful", digits=0)
        add("Elapsed · s", "elapsed_s", digits=4)
    else:
        ranges = []
        for result in results:
            low = metric(result, latency + ".min_run_mean_us")
            high = metric(result, latency + ".max_run_mean_us")
            ranges.append(f"{number(low)} – {number(high)}" if low is not None else "—")
        rows.append(["Run means · µs", *ranges])
        add("Median run p50 · µs", latency + ".median_run_p50_us")
        add("Median run p99 · µs", latency + ".median_run_p99_us")
        add("Runs below 10 CPU ticks", "low_cpu_resolution_runs", digits=0)
    add(f"Max {label} · µs", latency + ".max_us")
    add("Logical payload · MiB/s", "application_bandwidth_Bps", 1 / 1048576)
    add("CPU · % of one core", "cpu.percent_one_core")
    add("CPU · µs/delivery", "cpu_us_per_successful_exchange")
    if group["scenario"]["placement"] != "native":
        add("Sender CPU · µs/delivery", "sender_cpu_us_per_success")
        add("Receiver CPU · µs/delivery", "receiver_cpu_us_per_success")
    return rows


def tcp_fairness_rows(repetitions):
    """Keep the original timing tables intact. Pair only confirmed sockets in the same block."""
    blocks = []
    for group in repetitions:
        block = {}
        for entry in group["methods"].values():
            result = entry["result"]
            if (entry["failure"] or not metric(result, "endpoint.tcp_buffers.verified")
                    or not result["preflight_success"] or not result["successful"]):
                continue
            config = result["configuration"]
            key = (config.get("tcp_buffer_bytes"), config.get("tcp_non_blocking_send"))
            block[key] = result
        blocks.append(block)
    small, large, blocking = [(size, policy) for _, size, policy in TCP_FAIRNESS_PROFILES]
    rpp = (None, None)
    rows = []
    for title, baseline, candidate in (
            ("ROS 208 KiB → 4 MiB, non-blocking", small, large),
            ("ROS non-blocking → blocking, 4 MiB", large, blocking),
            ("ROS 4 MiB non-blocking → RPP", large, rpp),
            ("ROS 4 MiB blocking → RPP", blocking, rpp)):
        pairs = [(block[baseline], block[candidate]) for block in blocks
                 if baseline in block and candidate in block and block[baseline]["round_trip"]["mean_us"] > 0]
        changes = [100 * (b["round_trip"]["mean_us"] / a["round_trip"]["mean_us"] - 1) for a, b in pairs]
        on_time = [100 * (b["within_period_fraction"] - a["within_period_fraction"]) for a, b in pairs]
        rows.append([title, f"{len(pairs)} / {len(blocks)}",
                     f"{median(changes):+.2f}%" if pairs else "—",
                     f"{median(on_time):+.2f} pp" if pairs else "—"])
    return rows


def workload_label(meta):
    size = (f"{meta['payload_bytes'] / 1048576:g} MiB"
            if meta["payload_bytes"] >= 1048576 and meta["payload_bytes"] % 1048576 == 0
            else f"{meta['payload_bytes']:,} B")
    version = "Historical workers" if meta["version"] == 1 else meta["buffer_policy"] + " buffers"
    return f"{meta['experiment']} · {size} · {meta['requested_hz']:g} Hz · {version}"


REPORT_NOTES = [
    "Read delivery and deadline results alongside latency. All measured windows count, including "
    "zero deliveries. Runs missing a usable export are listed separately. A failed probe indicates "
    "that no full-payload response or stream receipt was confirmed during preflight.",
    "Offered Hz counts actual attempts over the source window. Delivered Hz includes overruns and "
    "stream drain. Completed load counts deliveries per intended release. Within one period counts "
    "only deliveries by scheduled release plus one period, including skipped slots in the denominator.",
    "Reliable calls wait for completion. Reply budget misses include replies exceeding the elapsed-time "
    "budget and historical timeouts. A stalled worker can fail the run watchdog before exporting a trace.",
    "RTT includes validation. Stream age ends at first receiver callback entry. The receiver counts "
    "each published sequence once by the cutoff. Missing sequences may be lost or delayed past the cutoff.",
    "Means weight successful observations. Ranges span the smallest to largest run means. "
    "Run p50 and p99 summaries are medians across runs with deliveries. These are descriptive statistics.",
    "Logical payload counts both legs of a successful round trip and one leg for a delivered frame. "
    "Native RPP passes objects directly. ROS topic echoes use executor callbacks. Separate processes "
    "use loopback Cap’n Proto RPC or the selected ROS middleware. These architectures do different work.",
    "CPU includes both endpoint process trees and stream drain. Separate CPU times can overlap. "
    "Missing role information or incomplete process snapshots leave CPU fields blank.",
]


def write_comparison_report(root, groups, environment=None):
    sections = compact_sections(groups)
    introductory = ["Read delivery, scheduling and CPU together with observed latency. "
                    "Expand each comparison for individual measurements and failures."]
    if environment and "MALLOC_MMAP_THRESHOLD_" in environment:
        mmap = environment.get("MALLOC_MMAP_THRESHOLD_") or "unset"
        trim = environment.get("MALLOC_TRIM_THRESHOLD_") or "unset"
        introductory.append(f"Both frameworks inherit MALLOC_MMAP_THRESHOLD_={mmap}, "
                            f"MALLOC_TRIM_THRESHOLD_={trim}. See environment.json for other overrides.")
    if any(metric(entry["result"], "python_mode") in ("native-copy", "native-borrow")
           for group in groups for entry in group["methods"].values()):
        introductory.append("Native modes use a synchronous benchmark binding to the C++ RPC client. "
                            "Both expose a read-only reply view to Python and bypass the generated "
                            "Python client adapter. Compare native-copy with native-borrow to isolate "
                            "request borrowing.")
    if any(group["scenario"].get("tcp_fairness") for group in groups):
        introductory.append("TCP buffer comparison on loopback. Each block contains one RPP control "
                            "and three ROS service profiles. The first comparison changes the buffer "
                            "request and the second changes the send policy. Negative RTT changes mean "
                            "faster replies. Positive pp values mean a higher percentage of scheduled "
                            "releases completed on time.")
        introductory.append("Paired changes use medians over repetitions with a successful probe, "
                            "deliveries and verified sockets on both runs. RPP requires an observed "
                            "connection. ROS also requires both kernel limits on each endpoint to match "
                            "twice the requested size. The full tables retain unverified measurements. "
                            "Inspect tcp_buffers.json for the observed values.")
    elif any(metric(entry["result"], "configuration.ros_transport")
             for group in groups for entry in group["methods"].values()):
        introductory.append("RPP RPC and ROS TCP use loopback TCP. ROS SHM uses a 64 MiB shared-memory "
                            "segment. Both Fast DDS profiles disable data sharing. One-way stream age "
                            "is separate from request/reply latency.")
    if any(metric(entry["result"], "configuration.tcp_non_blocking_send")
           and not group["scenario"].get("tcp_fairness")
           for group in groups for entry in group["methods"].values()):
        introductory.append("The host limits Fast DDS socket buffers below the requested size. "
                            "ROS TCP request/reply uses non-blocking sends. A full queue can cause "
                            "fragment loss and reliable DDS retransmission. Compare runs with the "
                            "same send policy.")
    if any(entry["startup_timeouts"] for group in groups for entry in group["methods"].values()):
        introductory.append("Initial startup timeouts count each affected repetition once, including "
                            "those that recovered. All startup timeouts include repeated attempts. "
                            "Only timed measurements contribute to latency and delivery statistics.")
    if any(group["scenario"]["version"] == 1 for group in groups):
        introductory.append("Historical data retain the original sender allocation and timeout policies. "
                            "The C++ ROS sender copied the packet. Corrected accounting cannot remove that cost.")
    lines = ["# RPP and ROS communication comparison", ""]
    page = ["<!doctype html><html lang='en'><meta charset='utf-8'>",
            "<meta name='viewport' content='width=device-width, initial-scale=1'>",
            "<title>RPP and ROS communication comparison</title>",
            "<style>body{font:14px system-ui,sans-serif;margin:0;background:#f5f7fb;color:#182339}"
            "main{max-width:1100px;margin:auto;padding:28px 20px}h1{font-size:26px;margin:0 0 8px}"
            "h2{font-size:22px;margin:0 0 6px}h3{font-size:17px;margin:0}p{line-height:1.55}"
            ".intro,.meta,.placement{color:#536078}.workload{margin-top:32px}.grid{display:grid;"
            "grid-template-columns:repeat(auto-fit,minmax(min(100%,650px),1fr));gap:16px;margin-top:16px}"
            ".card{background:white;border:1px solid #dce3ed;border-radius:12px;padding:18px;min-width:0;overflow:auto}"
            ".placement{margin:3px 0 14px;font-size:13px}table{width:100%;border-collapse:collapse;table-layout:auto}"
            "th,td{padding:8px 6px;text-align:right;border-bottom:1px solid #edf0f5;"
            "font-variant-numeric:tabular-nums;overflow-wrap:anywhere}th:first-child,td:first-child{text-align:left;width:28%}"
            "th{font-size:12px;color:#536078}.rpp{color:#2458a4}.ros{color:#17684d}"
            "strong{font-weight:750;color:#146643}.runs{font-size:12px;color:#536078}"
            "details{margin-top:12px}summary{cursor:pointer;color:#37527c;padding:6px 0}"
            ".repeat{border-top:1px solid #dce3ed;padding-top:12px;margin-top:12px}"
            ".repeat h4{margin:0 0 6px}.error{color:#a52828;font-size:12px;overflow-wrap:anywhere}"
            ".notes{margin-top:24px}.notes p{max-width:900px}.metadata{font-size:13px;color:#536078}"
            "nav{display:flex;gap:10px;flex-wrap:wrap;margin:20px 0}nav a{color:#2458a4;background:#e8effa;"
            "padding:8px 12px;border-radius:8px;text-decoration:none}.run-cell{font-size:12px}"
            "</style><main><h1>RPP and ROS communication</h1>",
            ]
    for paragraph in introductory:
        lines.extend([paragraph, ""])
        page.append(f"<p class='intro'>{html.escape(paragraph)}</p>")
    page.append("<nav>")
    for index, section in enumerate(sections):
        page.append(f"<a href='#workload-{index}'>{html.escape(workload_label(section['metadata']))}</a>")
    page.append("</nav>")

    def table(columns, rows):
        header = ["Metric", *columns]
        page.append("<table><thead><tr>" + "".join(f"<th>{html.escape(cell)}</th>" for cell in header)
                    + "</tr></thead><tbody>")
        lines.extend(["| " + " | ".join(header) + " |", "| --- |" + " ---: |" * len(columns)])
        for row in rows:
            page.append("<tr>" + "".join(f"<td>{html.escape(cell)}</td>" for cell in row) + "</tr>")
            lines.append("| " + " | ".join(cell.replace("|", "\\|") for cell in row) + " |")
        page.append("</tbody></table>")
        lines.append("")

    names = {"cpp": "C++", "python": "Python"}
    for index, section in enumerate(sections):
        meta = section["metadata"]
        title = workload_label(meta)
        timing = (f"{meta['profile']} · {meta['duration_s']:g} s measurement · "
                  f"{meta['warmup_s']:g} s warmup")
        if meta["drain_s"] is not None and meta["experiment"] == "One-way streams":
            timing += f" · {meta['drain_s']:g} s drain"
        elif meta["reply_timeout_s"] is not None:
            timing += f" · {meta['reply_timeout_s']:g} s reply budget"
        lines.extend([f"## {title}", "", timing, ""])
        page.extend([f"<section class='workload' id='workload-{index}'><h2>{html.escape(title)}</h2>",
                     f"<p class='meta'>{html.escape(timing)}</p><div class='grid'>"])
        for repetitions in section["scenarios"]:
            group = aggregate_scenario(repetitions)
            scenario = group["scenario"]
            title = f"{names[scenario['sender']]} → {names[scenario['receiver']]}"
            placement = "One process" if scenario["placement"] == "native" else "Two processes · same host"
            columns = list(group["methods"])
            lines.extend([f"### {title} — {placement}", ""])
            page.extend([f"<article class='card'><h3>{html.escape(title)}</h3>",
                         f"<p class='placement'>{html.escape(placement)}</p>"])
            if scenario.get("tcp_fairness"):
                table(["Verified pairs", "Median RTT change", "Median on-time change"],
                      tcp_fairness_rows(repetitions))
            table(columns, metric_rows(group, columns))
            details = "<details><summary>Individual runs and metadata</summary>"
            lines.extend([details, ""])
            page.append(details)
            for repeat in repetitions:
                run = f"Run {repeat['scenario']['repeat']}"
                lines.extend([f"#### {run}", ""])
                page.append(f"<h4>{run}</h4>")
                table(columns, metric_rows(repeat, columns, detailed=True))
                for name, entry in repeat["methods"].items():
                    if entry["failure"]:
                        message = f"{name} — {entry['failure']}"
                        lines.extend([html.escape(message), ""])
                        page.append(f"<p class='error'>{html.escape(message)}</p>")
            lines.extend(["</details>", ""])
            page.append("</details></article>")
        page.append("</div></section>")
    lines.extend(["## Measurement definitions and limits", ""])
    page.append("<section class='notes'><h2>Measurement definitions and limits</h2>")
    for note in REPORT_NOTES:
        lines.extend([note, ""])
        page.append(f"<p>{html.escape(note)}</p>")
    page.append("</section></main></html>")
    (root / "report.md").write_text("\n".join(lines), encoding="utf-8")
    (root / "report.html").write_text("\n".join(page), encoding="utf-8")


def write_report(root, results, output=None):
    output = output or root
    write_json(output / "summary.json", results)
    fields = [
        "version", "backend", "protocol", "case", "profile", "repeat", "buffer_policy", "reply_access", "python_mode",
        "payload_bytes", "serialized_message_bytes", "requested_rate_hz", "offered_hz", "achieved_hz",
        "preflight_success", "scheduled_slots", "attempts", "successful", "missed_schedule_slots",
        "delivery_fraction", "schedule_completion_fraction", "within_period", "within_period_fraction",
        "reply_timeouts", "reply_deadline_misses", "missing_by_cutoff", "duplicates", "out_of_order",
        "late_deliveries", "latency_kind", "mean_us", "stddev_us", "p50_us", "p95_us", "p99_us",
        "p999_us", "max_us", "scheduled_p99_us", "scheduled_max_us", "application_bandwidth_Bps",
        "serialized_equivalent_bandwidth_Bps", "cpu_pct_one_core", "cpu_low_resolution",
        "duration_s", "warmup_s", "reply_timeout_s", "drain_s", "source_elapsed_s", "elapsed_s",
        "ros_qos", "reliability", "qos_depth", "rmw", "transport", "ros_transport", "tcp_non_blocking_send",
        "cpu_us_per_successful_exchange",
        "sender_cpu_us_per_success", "receiver_cpu_us_per_success",
    ]
    if any(result["configuration"].get("tcp_fairness") for result in results):
        fields.extend(["tcp_buffer_bytes", "tcp_buffers_verified"])
    with (output / "summary.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for result in results:
            latency = "one_way" if result["protocol"] == "stream" else "round_trip"
            row = {key: result.get(key, result["configuration"].get(key)) for key in fields}
            if "tcp_buffers_verified" in fields:
                row["tcp_buffers_verified"] = metric(result, "endpoint.tcp_buffers.verified")
            row.update({key: value for key, value in result[latency].items() if key in fields})
            row.update(latency_kind=latency, scheduled_max_us=result["scheduled_" + latency]["max_us"],
                       scheduled_p99_us=result["scheduled_" + latency]["p99_us"],
                       rmw=result["endpoint"].get("rmw"), transport=result["endpoint"].get("transport"),
                       cpu_pct_one_core=result["cpu"]["percent_one_core"],
                       cpu_low_resolution=result["cpu"]["low_resolution"])
            writer.writerow(row)
    groups = pair_results(root, results)
    write_json(output / "comparison.json", groups)
    write_json(output / "aggregates.json", [
        aggregate_scenario(repetitions) for section in compact_sections(groups)
        for repetitions in section["scenarios"]])
    manifest = root / "environment.json"
    environment = json.loads(manifest.read_text(encoding="utf-8")).get("environment") if manifest.exists() else None
    write_comparison_report(output, groups, environment)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--output", type=Path, help="Write only reports to a new directory, leaving inputs intact")
    args = parser.parse_args()
    if not args.results.is_dir():
        parser.error(f"Results directory does not exist: {args.results}")
    samples = sorted(args.results.glob("*/samples.csv"))
    if not samples and not (args.results / "plan.json").exists():
        parser.error(f"No exported samples or plan in {args.results}")
    results = [summarize(path.parent) for path in samples]
    if args.output:
        args.output = results_directory(args.output)
        print(f"Reports directory {args.output}")
    else:
        for path, result in zip(samples, results):
            write_json(path.parent / "summary.json", result)
    write_report(args.results, results, args.output)


if __name__ == "__main__":
    main()
