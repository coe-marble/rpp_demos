"""Run isolated, repeated RPP replacement experiments under controlled CPU load."""

import argparse
from dataclasses import asdict, dataclass
import json
import math
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import time

from results import read_json, summarize, write_report

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "communication"))
from measurement import write_json
from process_support import await_phase, environment, pause_between_blocks, proc_tree, results_directory, stop


@dataclass(frozen=True)
class Case:
    operation: str
    source: str = "cpp"
    candidate: str | None = None
    warm: bool = False


CASES = {
    "reference": Case("reference"),
    "inactive": Case("rebuild"),
    "active": Case("reload"),
    "composite": Case("reload", "pair"),
    "cpp_to_python": Case("switch", "cpp", "python", True),
    "python_to_cpp": Case("switch", "python", "cpp", True),
    "stateful_cold": Case("switch", "cpp", "cpp"),
    "stateful_warm": Case("switch", "cpp", "cpp", True),
    "incompatible": Case("admission"),
    "activation_failure": Case("switch", "cpp", "reject", True),
    "external_loss": Case("switch", "python", "cpp", True),
    "in_flight": Case("reload"),
}


def make_plan(args):
    rng = random.Random(args.seed)
    matrix = [(name, load) for name in args.case for load in args.load_percent]
    plan = []
    for repeat in range(1, args.repeats + 1):
        rng.shuffle(matrix)
        for name, load in matrix:
            label = f"{name}-load{load:02d}-r{repeat:03d}"
            plan.append({
                **asdict(CASES[name]), "case": name, "load_percent": load, "repeat": repeat,
                "directory": str(args.output / label), "worker": args.worker,
                "state": str(args.state / "state.json") if args.state else None,
                # Losing a host can leave a retained, unclosable slot.
                "cycles": 1 if name == "external_loss" else args.cycles,
                "period_ns": round(1e9 / args.rate_hz), "before": args.before,
                "after": args.after, "hold_ns": round(1e6 * args.hold_ms),
            })
    return plan


def memory_snapshot(pid, cycle):
    processes = []
    for child in sorted(proc_tree([pid])):
        try:
            lines = Path(f"/proc/{child}/status").read_text().splitlines()
        except (FileNotFoundError, ProcessLookupError):
            continue
        sizes = {line.split(":")[0]: int(line.split()[1]) for line in lines
                 if line.startswith(("VmRSS:", "VmHWM:"))}
        processes.append({"pid": child, "rss_kib": sizes.get("VmRSS"),
                          "peak_rss_kib": sizes.get("VmHWM")})
    rss = next(row["rss_kib"] for row in processes if row["pid"] == pid)
    return {"cycle": cycle, "worker_rss_kib": rss, "processes": processes}


def run_worker(config, timeout):
    directory = Path(config["directory"])
    directory.mkdir()
    path = directory / "config.json"
    write_json(path, config)
    env = os.environ.copy()
    env["RPP_HOME"] = read_json(Path(config["state"]))["home"]
    env.pop("RPP_REPLACEMENT_EXIT_MARKER", None)
    if config["case"] == "external_loss":
        env["RPP_REPLACEMENT_EXIT_MARKER"] = str(directory / "exited.pid")
    command = [config["worker"], str(path)]
    write_json(directory / "command.json", command)
    with (directory / "worker.log").open("w") as log:
        process = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        try:
            with (directory / "memory.jsonl").open("w") as memory:
                for cycle in range(config["cycles"] + 1):
                    await_phase(directory / f"{cycle}.ready", [process], time.monotonic() + timeout)
                    entry = memory_snapshot(process.pid, cycle)
                    memory.write(json.dumps(entry) + "\n")
                    memory.flush()
                    (directory / f"{cycle}.ack").touch()
            if process.wait(timeout=timeout):
                raise RuntimeError("Worker shutdown failed, inspect worker.log")
        finally:
            stop(process)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, help="Directory created by replacement/prepare.py")
    parser.add_argument("--output", type=Path, required=True, help="Results directory, numbered if taken")
    parser.add_argument("--plan", action="store_true", help="Print matrix without launching workers")
    parser.add_argument("--case", nargs="+", choices=tuple(CASES), default=list(CASES))
    parser.add_argument("--load-percent", type=int, nargs="+", default=[0, 50],
                        help="Thread CPU budget per guarded call, as percent of one period")
    parser.add_argument("--rate-hz", type=float, default=20.0)
    parser.add_argument("--before", type=int, default=6, help="Completed calls before request")
    parser.add_argument("--after", type=int, default=6, help="Scheduled releases after decision")
    parser.add_argument("--hold-ms", type=float, default=75.0)
    parser.add_argument("--repeats", type=int, default=3, help="Independent processes per case/load")
    parser.add_argument("--block-cooldown", type=float, default=0, help="Idle seconds between repetitions")
    parser.add_argument("--cycles", type=int, default=5, help="Replacements per process")
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--timeout", type=float, default=60, help="Watchdog seconds per checkpoint")
    parser.add_argument("--worker", default="rpp_bench_replacement")
    args = parser.parse_args()
    args.output = args.output.expanduser().absolute()
    if not math.isfinite(args.block_cooldown) or args.block_cooldown < 0:
        parser.error("Block cooldown must be nonnegative and finite")
    if args.state:
        args.state = args.state.expanduser().resolve()
    if args.before < 2 or min(args.after, args.repeats, args.cycles) < 1:
        parser.error("Use at least two pre-request calls and positive after, repeats and cycles")
    if len(set(args.case)) != len(args.case) or len(set(args.load_percent)) != len(args.load_percent):
        parser.error("Remove duplicate cases or load levels")
    if any(load < 0 or load > 100 for load in args.load_percent):
        parser.error("Use load levels from 0 to 100")
    if not 0.1 <= args.rate_hz <= 100000 or not 0.001 <= args.hold_ms <= 4000:
        parser.error("Use 0.1..100000 Hz and 0.001..4000 ms hold time")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("Use a positive finite timeout")
    if not args.plan:
        if sys.platform != "linux" or not shutil.which(args.worker):
            parser.error("Use Linux and source the replacement worker installation")
        if not args.state or not (args.state / "state.json").is_file():
            parser.error("Specify the isolated --state directory created by prepare.py")
        if any("python" in (CASES[name].source, CASES[name].candidate) for name in args.case):
            if not shutil.which("rpp_component_server_python"):
                parser.error("Cannot find rpp_component_server_python")
    return args


def main():
    args = parse_args()
    plan = make_plan(args)
    if args.plan:
        results_directory(args.output, plan, preview=True)
        print(json.dumps(plan, indent=2))
        return
    args.output = results_directory(args.output, plan)
    print(f"Results directory {args.output}", flush=True)
    write_json(args.output / "environment.json", dict(environment(), order_seed=args.seed,
                                                     block_cooldown_s=args.block_cooldown))
    write_json(args.output / "plan.json", plan)
    results, failures = [], []
    for index, config in enumerate(plan, 1):
        directory = Path(config["directory"])
        print(f"[{index}/{len(plan)}] {directory.name}", flush=True)
        try:
            worker_error = None
            try:
                run_worker(config, args.timeout)
            except Exception as error:
                # Preserve completed measurements even if a later cycle or close blocks.
                if not (directory / "1.json").is_file():
                    raise
                worker_error = str(error)
            result = summarize(directory, worker_error)
            write_json(directory / "summary.json", result)
            results.append(result)
            if result["issues"]:
                failures.append({"run": directory.name, "error": result["issues"]})
        except Exception as error:
            failures.append({"run": directory.name, "error": str(error)})
            print(f"  FAILED: {error}", file=sys.stderr, flush=True)
        write_json(args.output / "failures.json", failures)
        write_report(args.output, results, failures)
        pause_between_blocks(plan, index, args.block_cooldown)
    print(f"Report in {args.output / 'report.md'}")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
