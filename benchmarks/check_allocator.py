"""Run after D5. Compare fresh processes without changing D5 or its cache."""

import argparse
from contextlib import ExitStack
import csv
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time

from setup_suite import HERE, default_root, fixture_state

COMM = HERE / "communication"
sys.path.insert(0, str(COMM))
from process_support import proc_tree, results_directory
from python_worker import native_client, validate, validate_payload

SMALL = 64
LARGE = 10 * 1024 * 1024


def rss(pid):
    # Current resident memory, not the process high-water mark.
    for line in Path(f"/proc/{pid}/smaps_rollup").read_text().splitlines():
        if line.startswith("Rss:"):
            return round(int(line.split()[1]) / 1024, 2)
    raise RuntimeError(f"No RSS reading for process {pid}")


def measure(exchange, size, count):
    # Keep the application buffer inside this function so the large one is
    # dropped before measuring retained memory and resuming small requests.
    from rpp_plugin_types.communication_benchmarks import Endpoint
    packet = Endpoint.Packet(sequence=0, payload=b"Z" * size)
    exchange(packet)
    samples = []
    cpu = time.process_time_ns()
    for seq in range(1, count + 1):
        packet.sequence = seq
        start = time.perf_counter_ns()
        exchange(packet)
        samples.append(time.perf_counter_ns() - start)
    cpu = (time.process_time_ns() - cpu) / count
    samples.sort()
    return dict(p50_us=round(statistics.median(samples) / 1000, 2),
                p95_us=round(samples[(95 * count - 1) // 100] / 1000, 2),
                client_cpu_us=round(cpu / 1000, 2))


def probe(root, receiver, mode, bursts):
    state = json.loads((fixture_state("communication", root) / "state.json").read_text())
    os.environ["RPP_HOME"] = state["home"]
    from rpp_plugin_registrator.library_manager import LibraryManager
    from rpp_py.adapter_info import AdapterClientParams
    from rpp_py.build_requests import ScriptDescriptionPath, ScriptRequest
    from rpp_py.context_builder import ComponentRuntimeBuilder
    from rpp_py.data_manager import DataManager
    from rpp_py.external_component_process import (
        CppExternalComponentProcess, ExternalComponentProcess, ExternalComponentSpec)
    from rpp_py.logger import RppLogger, LoggerOptions, LogLevel
    from rpp_py.plugin_loader import PluginAdapter

    manager = LibraryManager(rpp_home=Path(state["home"]))
    logger = RppLogger(LoggerOptions(level=LogLevel.ERROR, name="allocator_probe"))
    builder = ComponentRuntimeBuilder(logger=logger, data_manager=DataManager(
        library_manager=manager, workspace_path=state["workspace"]))
    binary = root / "install/rpp_communication_benchmarks/bin/rpp_bench_rpp_cpp"
    with ExitStack() as stack:
        script = builder.build_script(ScriptRequest(ScriptDescriptionPath(state["scripts"]["python_subprocess"])))
        stack.callback(script.close)
        script.configure().require_success("configure script")
        context = script.get_context()
        context.activate_subcomponents().require_success("activate source")
        source = context.get_subcomponent_instance("source")
        record = state["responders"][receiver]
        adapter = PluginAdapter.create_client(manager, manager.get_plugin_info_from_lib(record["plugin"]),
            AdapterClientParams(plugin_name=record["plugin"], connection_name="benchmark"), logger=logger)
        spec = ExternalComponentSpec(record["path"], record["plugin"], "benchmark",
                                     "communication_benchmarks::Endpoint")
        cls = CppExternalComponentProcess if receiver == "cpp" else ExternalComponentProcess
        host = cls(components=[(adapter, spec)], rpp_home=state["home"], logger=logger,
                   command=str(binary if receiver == "cpp" else COMM / "python_server.py"))
        pid = os.getpid()
        existing = proc_tree([pid])
        if mode == "sync":
            stack.callback(host.close)
            host.prepare()
            host.configure_component("benchmark").require_success("configure")
            host.activate_component("benchmark").require_success("activate")

            def exchange(packet):
                reply = adapter.exchange(source.exchange(packet))
                validate(reply, packet.sequence, packet.payload, True)
        else:
            client = native_client(stack, host, dict(cpp_server=str(binary), watchdog_slack_s=15, reply_timeout_s=2))

            def exchange(packet):
                packet = source.exchange(packet)
                borrow = mode == "borrow" and len(packet.payload) == LARGE
                reply = (client.exchange(packet.sequence, packet.payload) if mode == "borrow" else
                         client.exchange(packet.sequence, packet.payload, borrow=False))
                if reply.borrowed != borrow:
                    raise RuntimeError("Unexpected borrowing mode")
                validate_payload(reply.sequence, memoryview(reply), packet.sequence, packet.payload)

        measure(exchange, SMALL, 300)
        children = proc_tree([pid]) - existing
        if len(children) != 1:
            raise RuntimeError(f"Expected one responder, found {children}")
        peer = children.pop()
        rows = []
        phases = [("before", SMALL, 3000)]
        phases.extend(("burst", LARGE, 30) for _ in range(bursts))
        phases.append(("after", SMALL, 3000))
        for index, (phase, size, count) in enumerate(phases):
            result = measure(exchange, size, count)
            time.sleep(1)
            rows.append(dict(receiver=receiver, mode=mode, phase=phase, step=index, size=size, calls=count, **result,
                             client_rss_mib=rss(pid), server_rss_mib=rss(peer)))
        return rows


def compare(output):
    """Report within-pair differences before taking medians across launches."""
    with (output / "summary.csv").open(newline="") as stream:
        groups = {}
        for row in csv.DictReader(stream):
            key = row["receiver"], row["mode"]
            pairs = groups.setdefault(key, {})
            profile = pairs.setdefault(row["repeat"], {}).setdefault(row["profile"], [])
            profile.append(row)

    lines = ["# Allocator comparison", "",
             "Median paired changes from default to tuned. Negative percentages mean lower latency or CPU. "
             "RSS columns show the change from before to after all bursts, in MiB, for default / tuned.", "",
             "| Responder | Client | 64 B p50 before / after | 64 B p95 before / after | 10 MiB p50 | "
             "10 MiB client CPU | Client RSS | Server RSS |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for (receiver, mode), pairs in groups.items():
        def change(phase, field):
            def value(rows):
                return statistics.median(float(r[field]) for r in rows if r["phase"] == phase)
            deltas = []
            for pair in pairs.values():
                baseline = value(pair["default"])
                if baseline:
                    deltas.append(100 * (value(pair["tuned"]) / baseline - 1))
            return f"{statistics.median(deltas):+.1f}%" if deltas else "n/a"

        def retained(field):
            def delta(rows):
                return float(rows[-1][field]) - float(rows[0][field])
            return " / ".join(f"{statistics.median(delta(p[k]) for p in pairs.values()):+.1f}"
                              for k in ("default", "tuned"))

        fields = [receiver, mode]
        for metric in ("p50_us", "p95_us"):
            fields.append(" / ".join(change(phase, metric) for phase in ("before", "after")))
        fields.extend([change("burst", "p50_us"), change("burst", "client_cpu_us"),
                       retained("client_rss_mib"), retained("server_rss_mib")])
        lines.append("| " + " | ".join(fields) + " |")
    text = "\n".join(lines) + "\n"
    (output / "comparison.md").write_text(text)
    print(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=default_root("communication"))
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--bursts", type=int, default=1, help="10 MiB bursts per process pair")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--worker", nargs=3, help=argparse.SUPPRESS)
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    if args.worker:
        receiver, mode, path = args.worker
        Path(path).write_text(json.dumps(probe(root, receiver, mode, args.bursts), indent=2))
        return
    if min(args.repeats, args.bursts) < 1:
        parser.error("Use at least one repetition and one burst")
    if os.getenv("LD_PRELOAD") or "glibc.malloc." in os.getenv("GLIBC_TUNABLES", ""):
        parser.error("Start in a shell without LD_PRELOAD or glibc allocator overrides")
    env = os.environ.copy()
    for key in ("MALLOC_MMAP_THRESHOLD_", "MALLOC_TRIM_THRESHOLD_"):
        env.pop(key, None)
    if not args.dry_run:
        subprocess.run(["bash", COMM / "setup.sh", "--root", root, "--native-python"], env=env, check=True)
    output = results_directory(root / "allocator-check", preview=args.dry_run)
    print(f"Output {output}", flush=True)
    for rep in range(1, args.repeats + 1):
        for receiver in ("cpp", "python"):
            for mode in ("sync", "copy", "borrow"):
                profiles = ("default", "tuned") if rep % 2 else ("tuned", "default")
                for profile in profiles:
                    name = f"{rep}-{receiver}-{mode}-{profile}"
                    print(name, flush=True)
                    if args.dry_run:
                        continue
                    target = output / (name + ".json")
                    cmd = ["bash", HERE / "with_environment.sh", root / "install/setup.bash"]
                    if profile == "tuned":
                        cmd += ["python3", "-m", "rpp_py.allocator"]
                    subprocess.run([*cmd, "python3", Path(__file__).resolve(), "--root", root,
                                    "--bursts", str(args.bursts), "--worker", receiver, mode, target], env=env, check=True)
                    rows = json.loads(target.read_text())
                    with (output / "summary.csv").open("a", newline="") as stream:
                        writer = csv.DictWriter(stream, fieldnames=["repeat", "profile", *rows[0]])
                        if not stream.tell():
                            writer.writeheader()
                        for row in rows:
                            writer.writerow(dict(repeat=rep, profile=profile, **row))
                    a, c = rows[0], rows[-1]
                    burst_us = statistics.median(r["p50_us"] for r in rows[1:-1])
                    print(f"  64 B p50 {a['p50_us']} -> {c['p50_us']} us, 10 MiB {burst_us/1000:.2f} ms, "
                          f"retained MiB client {c['client_rss_mib']-a['client_rss_mib']:+.1f}, "
                          f"server {c['server_rss_mib']-a['server_rss_mib']:+.1f}", flush=True)

    if not args.dry_run:
        compare(output)


if __name__ == "__main__":
    main()
