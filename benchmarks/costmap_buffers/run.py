"""Repeat the native costmap comparison and preserve each worker's output."""

import argparse
import json
import math
from pathlib import Path
import random
import re
import shutil
from statistics import median
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "communication"))
from measurement import write_json
from process_support import environment, pause_between_blocks, results_directory


# Width, height and updates per path from the costmap runbook.
GRIDS = {"small": (64, 64, 5000), "default": (640, 640, 2000), "large": (1024, 1024, 2000)}


def make_plan(args):
    order = random.Random(args.seed)
    plan = []
    for repeat in range(1, args.repeats + 1):
        block = []
        for name in args.case:
            width, height, updates = GRIDS[name]
            block.append({"case": name, "width": width, "height": height,
                          "updates": args.updates or updates, "repeat": repeat,
                          "directory": str(args.output / f"{name}-{repeat}")})
        order.shuffle(block)
        plan.extend(block)
    return plan


def run_case(config, worker):
    directory = Path(config["directory"])
    directory.mkdir()
    command = [worker, str(config["width"]), str(config["height"]), str(config["updates"])]
    write_json(directory / "config.json", config)
    write_json(directory / "command.json", command)
    log = directory / "worker.log"
    with log.open("w", encoding="utf-8") as stream:
        subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT, check=True)

    # Keep the existing standalone C++ CLI and retain its original precision.
    output = log.read_text(encoding="utf-8")
    result = dict(config)
    for path in ("memcpy", "borrow"):
        match = re.search(rf"^{path}\s+mean (\S+) us\s+median (\S+) us\s+p95 (\S+) us",
                          output, re.MULTILINE)
        if not match:
            raise ValueError(f"Missing {path} measurements in {log}")
        result[path] = dict(zip(("mean_us", "median_us", "p95_us"), map(float, match.groups())))
    ratio = re.search(r"Copy / borrow mean time ratio: (\S+)\s+checksum: (\d+)", output)
    if not ratio:
        raise ValueError(f"Missing ratio or checksum in {log}")
    result.update(ratio=float(ratio[1]), checksum=int(ratio[2]))
    write_json(directory / "summary.json", result)
    return result


def write_report(output, plan, results, failures):
    write_json(output / "summary.json", results)
    write_json(output / "failures.json", failures)
    lines = ["# Costmap buffer benchmark", "",
             f"{len(results)} of {len(plan)} runs completed successfully. {len(failures)} failed.", "",
             "Times are medians of the per-run means in microseconds per update. "
             "A median copy/borrow ratio above one favors borrowing.", "",
             "| Grid | Updates per path | Runs | Copy µs | Borrow µs | Copy/borrow |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for name in GRIDS:
        cases = [row for row in plan if row["case"] == name]
        if not cases:
            continue
        rows = [row for row in results if row["case"] == name]
        grid = cases[0]
        metrics = "— | — | —"
        if rows:
            copy = median(row["memcpy"]["mean_us"] for row in rows)
            borrow = median(row["borrow"]["mean_us"] for row in rows)
            ratio = median(row["ratio"] for row in rows)
            metrics = f"{copy:.3f} | {borrow:.3f} | {ratio:.3f}"
        lines.append(f"| {grid['width']} × {grid['height']} | {grid['updates']} | "
                     f"{len(rows)}/{len(cases)} | {metrics} |")
    (output / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Results directory, numbered if taken")
    parser.add_argument("--worker", default="costmap_buffers")
    parser.add_argument("--case", nargs="+", choices=tuple(GRIDS), default=list(GRIDS))
    parser.add_argument("--updates", type=int, help="Override the number of updates per path")
    parser.add_argument("--repeats", type=int, default=10)
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--block-cooldown", type=float, default=0, help="Idle seconds between repetitions")
    parser.add_argument("--plan", action="store_true", help="Print the matrix without running workers")
    args = parser.parse_args()
    if args.repeats < 1 or (args.updates is not None and args.updates < 1):
        parser.error("Use positive repetitions and updates")
    if len(args.case) != len(set(args.case)):
        parser.error("Remove duplicate grid cases")
    if not math.isfinite(args.block_cooldown) or args.block_cooldown < 0:
        parser.error("Block cooldown must be nonnegative and finite")
    worker = shutil.which(args.worker)
    if not args.plan and not worker:
        parser.error("Pass --worker with the installed costmap_buffers path or use run_all.sh")
    plan = make_plan(args)
    output = results_directory(args.output, plan, preview=args.plan)
    if args.plan:
        print(json.dumps(plan, indent=2))
        return
    print(f"Results directory {output}", flush=True)
    write_json(output / "environment.json", dict(environment(), order_seed=args.seed,
                                                block_cooldown_s=args.block_cooldown))
    write_json(output / "plan.json", plan)
    results, failures = [], []
    for index, config in enumerate(plan, 1):
        label = Path(config["directory"]).name
        print(f"[{index}/{len(plan)}] {label}", flush=True)
        try:
            results.append(run_case(config, worker))
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            failures.append({"run": label, "error": str(error)})
            print(f"  FAILED: {error}", file=sys.stderr, flush=True)
        write_report(output, plan, results, failures)
        pause_between_blocks(plan, index, args.block_cooldown)
    print(f"Report in {output / 'report.md'}")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
