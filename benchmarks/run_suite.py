"""Run a benchmark suite or all four suites in order, with setup and cooldowns."""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import shlex
import subprocess
import sys
import time

from communication.process_support import results_directory
from setup_suite import HERE, PACKAGES, default_root, suite_root


REMOTE = ["cpp_subprocess", "python_subprocess", "cpp_to_python", "python_to_cpp"]
QUICK = {
    "execution": ["--warmup-batches", "1", "--batches", "3"],
    "communication": ["--profile", "medium", "--rate-hz", "30", "--ros-protocol", "service", "topics",
                      "--buffer-policy", "reuse", "fresh", "--warmup", "1", "--duration", "2"],
    "costmap_buffers": ["--updates", "20"],
    "replacement": ["--case", "reference", "stateful_warm", "cpp_to_python", "python_to_cpp",
                    "--load-percent", "0", "--cycles", "1"],
}
# The first part of each name is the restart selector. Each phase keeps its
# own randomized repetition blocks and produces a complete standalone report.
PHASES = {
    "execution": {
        "A-native": ["--suite", "native"],
        "B-hierarchy": ["--suite", "hierarchy"],
        "C-language": ["--suite", "language"],
    },
    "communication": {
        "D1-general": ["--ros-protocol", "service", "topics", "--buffer-policy", "reuse"],
        "D2-payload": ["--profiles", HERE / "communication/sweep.json", "--case", *REMOTE,
                       "--ros-protocol", "service", "--buffer-policy", "reuse"],
        "D3-frequency": ["--profile", "medium", "--rate-hz", "10", "30", "60", "100", "200", "400",
                         "--case", *REMOTE, "--ros-protocol", "service", "--buffer-policy", "reuse"],
        "D4-allocation": ["--profile", "medium", "large_slow", "--rate-hz", "30",
                          "--case", "cpp_native", "cpp_subprocess", "cpp_to_python",
                          "--ros-protocol", "service", "topics", "--buffer-policy", "reuse", "fresh"],
        "D5-python": ["--profile", "medium", "large_slow", "--rate-hz", "30",
                      "--case", "python_to_cpp", "python_subprocess", "--ros-protocol", "service", "topics",
                      "--buffer-policy", "reuse", "--include-python-view"],
        "D6-streaming": ["--backend", "ros2", "--ros-protocol", "stream", "--ros-qos", "reliable", "sensor",
                         "--case", *REMOTE, "--profile", "medium", "large_slow", "--rate-hz", "30"],
    },
    "costmap_buffers": {"grids": []},
    "replacement": {
        "nominal": ["--case", "reference", "inactive", "active", "composite", "cpp_to_python",
                    "python_to_cpp", "stateful_cold", "stateful_warm"],
        "faults": ["--case", "incompatible", "activation_failure", "in_flight", "external_loss"],
    },
}


def parse_args():
    suite = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] in PHASES else "all"
    names = list(PACKAGES if suite == "all" else PHASES[suite])
    selectors = [name.split("-")[0] for name in names]
    parser = argparse.ArgumentParser(prog="run_all.sh", description=__doc__)
    parser.add_argument("suite", choices=["all", *PACKAGES], help=argparse.SUPPRESS)
    parser.add_argument("--root", type=Path, help="Cache root (one child per suite for the master)")
    parser.add_argument("--output", type=Path, help="Results path, numbered if taken (default ROOT/results)")
    parser.add_argument("--cooldown", type=int, default=60, help="Seconds between phases or suites (60)")
    parser.add_argument("--block-cooldown", type=int, default=15, help="Seconds between repetitions (15)")
    parser.add_argument("--repeats", type=int, default=10, help="Repetitions after the quick check (10)")
    parser.add_argument("--from", dest="first", choices=selectors, default=selectors[0])
    parser.add_argument("--through", choices=selectors, default=selectors[-1])
    parser.add_argument("--quick-only", action="store_true", help="Run setup and quick checks only")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing, building or sleeping")
    args = parser.parse_args()
    if args.repeats < 1 or min(args.cooldown, args.block_cooldown) < 0:
        parser.error("Use positive repetitions and nonnegative cooldowns")
    first = selectors.index(args.first)
    last = selectors.index(args.through)
    if first > last:
        parser.error("--from must precede or equal --through")
    if args.root:
        args.root = args.root.expanduser().absolute()
    return args, names[first:last + 1]


class Sequence:
    def __init__(self, path, preview, cooldown):
        self.output = results_directory(path, preview=preview)
        self.preview = preview
        self.cooldown = cooldown
        self.log(f"Results directory {self.output}")

    def log(self, message):
        if self.preview:
            print(f"[preview] {message}", flush=True)
            return
        line = f"[{datetime.now(timezone.utc).isoformat(timespec='seconds')}] {message}"
        print(line, flush=True)
        with (self.output / "sequence.log").open("a", encoding="utf-8") as stream:
            print(line, file=stream)

    def pause(self):
        if self.cooldown:
            self.log(f"Cooling down for {self.cooldown} s")
            if not self.preview:
                time.sleep(self.cooldown)

    def run(self, name, command, *, launcher=False):
        # Expand nested previews through the same scripts, without starting
        # any build, worker or timing command.
        if self.preview and launcher:
            command = [*command, "--dry-run"]
        self.log(f"{name}  {shlex.join([str(arg) for arg in command])}")
        if self.preview:
            if launcher:
                subprocess.run(command, check=True)
            return
        path = self.output / f"{name}.log"
        with path.open("x", encoding="utf-8") as log:
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, errors="replace") as process:
                for line in process.stdout:
                    print(line, end="", flush=True)
                    log.write(line)
                    log.flush()
        if process.returncode:
            self.log(f"Stopped at {name}. See {path}")
            raise SystemExit(process.returncode)
        self.log(f"Completed {name}")


def run_all(sequence, args, names):
    for index, name in enumerate(names):
        if index:
            sequence.pause()
        cache = suite_root(name, args.root)
        command = ["bash", HERE / name / "run_all.sh", "--root", cache,
                   "--output", sequence.output / name, "--cooldown", str(args.cooldown),
                   "--block-cooldown", str(args.block_cooldown), "--repeats", str(args.repeats)]
        if args.quick_only:
            command.append("--quick-only")
        sequence.run(name, command, launcher=True)


def worker_options(suite, root, phase):
    prefix = root / "install" / PACKAGES[suite]
    if suite == "costmap_buffers":
        return ["--worker", prefix / "lib" / PACKAGES[suite] / "costmap_buffers"]
    options = ["--state", root / "state"]
    if suite == "communication":
        ros = ["--cpp-ros", prefix / "bin/rpp_bench_ros_cpp"]
        if phase == "D6-streaming":
            return ros
        return [*options, *ros, "--cpp-rpp", prefix / "bin/rpp_bench_rpp_cpp"]
    return [*options, "--worker", prefix / "bin" / f"rpp_bench_{suite}"]


def run_suite(sequence, args, root, names):
    directory = HERE / args.suite
    sequence.run("setup", ["bash", directory / "setup.sh", "--root", root], launcher=True)
    environment = ["bash", HERE / "with_environment.sh", root / "install/setup.bash"]
    if not args.quick_only and "D5-python" in names:
        # Catch an incompatible Python environment before spending hours on D1–D4.
        sequence.run("check-python-view", [*environment, "python3", "-c",
                     "from importlib.metadata import version\nfrom packaging.version import Version\n"
                     "if Version(version('pycapnp')) < Version('2.3.0'):\n"
                     "    raise SystemExit('D5 requires pycapnp 2.3.0 or later')"])

    phases = {"quick": QUICK[args.suite]}
    if not args.quick_only:
        phases.update({name: PHASES[args.suite][name] for name in names})
    for name, options in phases.items():
        if name != "quick":
            sequence.pause()
        if name == "faults":
            sequence.log("The external_loss case deliberately exits its own Python component host.")
        sequence.run(name, [*environment, "python3", "-u", directory / "run.py",
                            "--output", sequence.output / name, *worker_options(args.suite, root, name),
                            "--repeats", "1" if name == "quick" else str(args.repeats),
                            "--block-cooldown", str(args.block_cooldown), *options])


def main():
    args, names = parse_args()
    root = args.root or default_root(args.suite)
    sequence = Sequence(args.output or root / "results", args.dry_run, args.cooldown)
    if args.suite == "all":
        run_all(sequence, args, names)
    else:
        run_suite(sequence, args, root, names)
    if not args.dry_run:
        sequence.log(f"Finished. Results in {sequence.output}")


if __name__ == "__main__":
    main()
