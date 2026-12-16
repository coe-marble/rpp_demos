"""Run native, hierarchy and language experiments without building or registering."""

import argparse
from dataclasses import asdict
import json
import math
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import time
import uuid

from matrix import CASES
from results import advance, read_json, summarize, write_report

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "communication"))
from measurement import write_json
from process_support import (
    await_phase, cpu_delta, cpu_snapshot, environment, pause_between_blocks, results_directory, stop)


def make_plan(args):
    chosen = args.case or [name for name, case in CASES.items()
                           if not args.suite or case.suite in args.suite]
    state = str(args.state.expanduser().resolve() / "state.json") if args.state else None
    worker = shutil.which(args.worker) or args.worker
    order = random.Random(args.seed)
    plan = []
    for repeat in range(1, args.repeats + 1):
        # Paired inputs and randomized complete blocks limit machine drift.
        seed_value = order.getrandbits(64)
        names = chosen.copy()
        order.shuffle(names)
        for name in names:
            case = CASES[name]
            config = asdict(case)
            config["case"] = config.pop("name")
            batch = args.batch_size or case.batch_size
            config.update(
                stages=case.stages, depth=case.depth, fanout=case.fanout,
                rpc_calls=case.rpc_calls, batch_size=batch, batches=args.batches,
                warmup_batches=args.warmup_batches, seed_value=seed_value,
                expected_first=advance(seed_value, case.stages),
                expected_warmup=advance(seed_value, case.stages * batch * args.warmup_batches),
                repeat=repeat, worker=worker, state=state if case.roots else None,
                directory=str(args.output / f"{name}-{repeat}"))
            if name == "ros_intra":
                config["topic"] = "/rpp_execution_" + uuid.uuid4().hex
            plan.append(config)
    return plan


def memory_snapshot(snapshot):
    """Report each process separately because shared pages can appear twice."""
    rows = []
    for pid, _ in sorted(snapshot):
        status = Path(f"/proc/{pid}/status").read_text().splitlines()
        sizes = {line.split(":")[0]: int(line.split()[1]) for line in status
                 if line.startswith(("VmRSS:", "VmHWM:"))}
        rows.append({"pid": pid, "rss_kib": sizes["VmRSS"], "peak_rss_kib": sizes["VmHWM"]})
    return rows


def run_case(config, timeout):
    directory = Path(config["directory"])
    directory.mkdir()
    path = directory / "config.json"
    write_json(path, config)
    env = os.environ.copy()
    if config["state"]:
        env["RPP_HOME"] = read_json(Path(config["state"]))["home"]
    command = ([sys.executable, str(ROOT / "python_worker.py")]
               if config["language"] == "python" else [config["worker"]])
    command.extend(["--config", str(path)])
    write_json(directory / "command.json", command)
    with (directory / "worker.log").open("w") as log:
        process = subprocess.Popen(command, env=env, stdout=log, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        try:
            # Keep child hosts alive until both CPU and resident memory have
            # been observed. Neither warmup nor sample export is in this window.
            await_phase(directory / "ready.json", [process], time.monotonic() + timeout)
            ready_memory = memory_snapshot(cpu_snapshot([process.pid]))
            before = cpu_snapshot([process.pid])
            start = time.monotonic()
            (directory / "go").touch()
            await_phase(directory / "done.json", [process], start + timeout)
            after = cpu_snapshot([process.pid])
            cpu = cpu_delta(before, after, time.monotonic() - start)
            write_json(directory / "cpu.json", cpu)
            write_json(directory / "memory.json", {
                "ready": ready_memory, "done": memory_snapshot(after)})
            (directory / "release").touch()
            if process.wait(timeout=timeout) != 0:
                raise RuntimeError("Worker shutdown failed, inspect worker.log")
        finally:
            stop(process)
    return summarize(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Results directory, numbered if taken")
    parser.add_argument("--state", type=Path, help="Isolated state created by execution/prepare.py")
    select = parser.add_mutually_exclusive_group()
    select.add_argument("--suite", nargs="+", choices=("native", "hierarchy", "language"))
    select.add_argument("--case", nargs="+", choices=tuple(CASES))
    parser.add_argument("--worker", default="rpp_bench_execution")
    parser.add_argument("--batches", type=int, default=201)
    parser.add_argument("--batch-size", type=int, help="Calls per clock interval, default per case")
    parser.add_argument("--warmup-batches", type=int, default=10)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--block-cooldown", type=float, default=0, help="Idle seconds between repetitions")
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--timeout", type=float, default=120, help="Watchdog seconds per phase")
    parser.add_argument("--plan", action="store_true", help="Print matrix without starting workers")
    args = parser.parse_args()
    args.output = args.output.expanduser().absolute()
    if not math.isfinite(args.block_cooldown) or args.block_cooldown < 0:
        parser.error("Block cooldown must be nonnegative and finite")
    if not 1 <= args.batches <= 1_000_000 or args.repeats < 1 or args.warmup_batches < 0:
        parser.error("Use 1..1000000 batches, positive repeats and nonnegative warmup")
    if args.batch_size is not None and args.batch_size < 1:
        parser.error("Batch size must be positive")
    if args.timeout <= 0 or not math.isfinite(args.timeout):
        parser.error("Timeout must be finite and positive")
    if args.case and len(set(args.case)) != len(args.case):
        parser.error("Each case may be selected only once")
    plan = make_plan(args)
    if args.plan:
        results_directory(args.output, plan, preview=True)
        print(json.dumps(plan, indent=2))
        return
    if sys.platform != "linux":
        parser.error("Process accounting requires Linux /proc")
    if any(row["roots"] for row in plan):
        if not args.state or not Path(args.state.expanduser(), "state.json").is_file():
            parser.error("RPP cases need --state from execution/prepare.py")
        scripts = read_json(args.state.expanduser() / "state.json").get("scripts", {})
        if any(row["roots"] and row["case"] not in scripts for row in plan):
            parser.error("Missing execution scripts, prepare a fresh execution state")
    if any(row["language"] == "cpp" or row["rpc_calls"] for row in plan):
        if not shutil.which(args.worker):
            parser.error(f"Cannot find {args.worker}, source the benchmark installation")

    args.output = results_directory(args.output, plan)
    print(f"Results directory {args.output}", flush=True)
    write_json(args.output / "environment.json", dict(environment(), order_seed=args.seed,
                                                     block_cooldown_s=args.block_cooldown))
    write_json(args.output / "plan.json", plan)
    results, failures = [], []
    for index, config in enumerate(plan, 1):
        label = f"{config['case']} #{config['repeat']}"
        print(f"[{index}/{len(plan)}] {label}", flush=True)
        try:
            result = run_case(config, args.timeout)
            write_json(Path(config["directory"]) / "summary.json", result)
            results.append(result)
        except Exception as error:
            failures.append({"case": config["case"], "repeat": config["repeat"],
                             "error": str(error)})
            print(f"  FAILED: {error}", file=sys.stderr, flush=True)
        write_json(args.output / "failures.json", failures)
        write_report(args.output, plan, results, failures)
        pause_between_blocks(plan, index, args.block_cooldown)
    print(f"Report: {args.output / 'report.md'}")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
