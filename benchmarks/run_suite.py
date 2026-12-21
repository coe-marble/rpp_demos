"""Run a benchmark suite or all four suites in order, with setup and cooldowns."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import time

from communication import fastdds_profiles
from communication.process_support import results_directory
from setup_suite import HERE, PACKAGES, default_root, fixture_state, suite_root


REMOTE = ["cpp_subprocess", "python_subprocess", "cpp_to_python", "python_to_cpp"]
# The alternative TCP profiles require a host with sufficient socket limits.
# Keep this diagnostic out of the default campaign and its restart ranges.
TCP_FAIRNESS = ["--tcp-fairness", "--profiles", HERE / "communication/sweep.json",
                "--profile", "kib_64", "mib_1", "mib_10", "--rate-hz", "30",
                "--case", *REMOTE, "--ros-protocol", "service", "--buffer-policy", "reuse"]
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
        "D3-frequency": ["--profiles", HERE / "communication/sweep.json", "--profile", "kib_64",
                         "--rate-hz", "10", "30", "60", "100", "200", "400", "1000", "2000",
                         "--case", *REMOTE, "--ros-protocol", "service", "--buffer-policy", "reuse"],
        "D4-allocation": ["--profile", "medium", "large_slow", "--rate-hz", "30",
                          "--case", "cpp_native", "cpp_subprocess", "cpp_to_python",
                          "--ros-protocol", "service", "topics", "--buffer-policy", "reuse", "fresh"],
        "D5-python": ["--profile", "medium", "large_slow", "--rate-hz", "30",
                      "--case", "python_to_cpp", "python_subprocess", "--ros-protocol", "service", "topics",
                      "--buffer-policy", "reuse", "--rpp-python-mode", "sync", "async", "--include-python-view"],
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
    # A suite name selects its full phase range. The master also accepts a
    # phase such as D2 so an interrupted campaign can continue across suites.
    names = []
    ranges = {}
    suites = PACKAGES if suite == "all" else [suite]
    for current in suites:
        start = len(names)
        for phase in PHASES[current]:
            ranges[phase.split("-")[0]] = (len(names), len(names))
            names.append(phase)
        if suite == "all":
            ranges[current] = (start, len(names) - 1)
    parser = argparse.ArgumentParser(prog="run_all.sh", description=__doc__)
    parser.add_argument("suite", choices=["all", *PACKAGES], help=argparse.SUPPRESS)
    parser.add_argument("--root", type=Path, help="Cache root (one child per suite for the master)")
    parser.add_argument("--output", type=Path, help="Results path, numbered if taken (default ROOT/results)")
    parser.add_argument("--cooldown", type=int, default=60, help="Seconds between phases or suites (60)")
    parser.add_argument("--block-cooldown", type=int, default=15, help="Seconds between repetitions (15)")
    parser.add_argument("--repeats", type=int, default=10, help="Repetitions per selected experiment (10)")
    if suite == "communication":
        parser.add_argument("--tcp-fairness", action="store_true",
                            help="Run only the TCP socket buffer and send policy comparison")
    if "communication" in suites:
        parser.add_argument("--large-payload-allocator", action="store_true",
                            help="Use the same glibc large-payload profile for all communication workers")
        parser.add_argument("--native-python", action=argparse.BooleanOptionalAction, default=None,
                            help="D5 compares native request copying and borrowing by default. "
                                 "Use --no-native-python to skip both native cases.")
        parser.add_argument("--startup-retries", type=int,
                            help="Communication retries before measurement (default 3, 0 disables)")
    parser.add_argument("--from", dest="first", choices=list(ranges))
    parser.add_argument("--through", choices=list(ranges))
    parser.add_argument("--quick-only", action="store_true", help="Run setup and quick checks only")
    parser.add_argument("--dry-run", action="store_true", help="Preview without writing, building or sleeping")
    args = parser.parse_args()
    if args.repeats < 1 or min(args.cooldown, args.block_cooldown) < 0:
        parser.error("Use positive repetitions and nonnegative cooldowns")
    if "communication" in suites and args.startup_retries is not None and args.startup_retries < 0:
        parser.error("--startup-retries must be nonnegative")
    first = ranges[args.first][0] if args.first else 0
    last = ranges[args.through][1] if args.through else len(names) - 1
    if first > last:
        parser.error("--from must precede or equal --through")
    if args.root:
        args.root = args.root.expanduser().absolute()
    if getattr(args, "tcp_fairness", False):
        if args.first or args.through or args.quick_only or args.native_python:
            parser.error("--tcp-fairness is a standalone communication experiment")
        # Check before reserving an output directory or starting setup.
        if not args.dry_run:
            try:
                fastdds_profiles.require_fairness_limits(fastdds_profiles.tcp_buffer_limits())
            except ValueError as error:
                parser.error(str(error))
        return args, ["tcp-fairness"]
    has_d5 = not args.quick_only and "D5-python" in names[first:last + 1]
    if getattr(args, "native_python", False) and not has_d5:
        parser.error("--native-python requires D5")
    # Resolve the default after phase selection so quick checks and other phases
    # can still run without the native Python extension.
    if has_d5 and args.native_python is None:
        args.native_python = True
    return args, names[first:last + 1]


class Sequence:
    def __init__(self, path, preview, cooldown):
        self.output = results_directory(path, preview=preview)
        self.preview = preview
        self.cooldown = cooldown
        self.failures = []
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
            return True
        path = self.output / f"{name}.log"
        with path.open("x", encoding="utf-8") as log:
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, errors="replace") as process:
                for line in process.stdout:
                    print(line, end="", flush=True)
                    log.write(line)
                    log.flush()
        status = process.returncode
        if status in (-signal.SIGINT, -signal.SIGTERM, 130, 143):
            self.log(f"Interrupted at {name}. See {path}")
            raise SystemExit(128 - status if status < 0 else status)
        if status:
            # A worker can export a complete report and still flag individual
            # runs. Defer the nonzero exit until all independent work is done.
            self.log(f"{name} exited with status {status}. See {path}")
            if not launcher or not self.read_suite_failures(name):
                self.failures.append({"step": name, "exit_code": status, "log": str(path)})
            return False
        self.log(f"Completed {name}")
        return True

    def read_suite_failures(self, name):
        # A suite can exit before writing its summary. Retain the launcher
        # failure in that case, and still run the other suites.
        path = self.output / name / "sequence_failures.json"
        try:
            records = json.loads(path.read_text(encoding="utf-8"))
            failures = [{"step": f"{name}/{record['step']}", "exit_code": record["exit_code"],
                         "log": record["log"]} for record in records]
        except (OSError, ValueError, KeyError, TypeError):
            return False
        self.failures.extend(failures)
        return bool(failures)

    def finish(self):
        if self.preview:
            return
        if self.failures:
            summary = self.output / "sequence_failures.json"
            summary.write_text(json.dumps(self.failures, indent=2) + "\n", encoding="utf-8")
            self.log(f"Finished with failures. See {summary}")
            for failure in self.failures:
                self.log(f"Failed {failure['step']} (exit {failure['exit_code']}). See {failure['log']}")
            raise SystemExit(1)
        self.log(f"Finished. Results in {self.output}")


def run_all(sequence, args, names):
    suites = [suite for suite in PACKAGES if any(phase in names for phase in PHASES[suite])]
    for index, name in enumerate(suites):
        if index:
            sequence.pause()
        cache = suite_root(name, args.root)
        selected = [phase.split("-")[0] for phase in PHASES[name] if phase in names]
        command = ["bash", HERE / name / "run_all.sh", "--root", cache,
                   "--output", sequence.output / name, "--cooldown", str(args.cooldown),
                   "--block-cooldown", str(args.block_cooldown), "--repeats", str(args.repeats),
                   "--from", selected[0], "--through", selected[-1]]
        if args.quick_only:
            command.append("--quick-only")
        if name == "communication":
            if args.large_payload_allocator:
                command.append("--large-payload-allocator")
            if args.native_python is not None:
                command.append("--native-python" if args.native_python else "--no-native-python")
        if name == "communication" and args.startup_retries is not None:
            command.extend(["--startup-retries", str(args.startup_retries)])
        sequence.run(name, command, launcher=True)


def worker_options(suite, root, phase):
    prefix = root / "install" / PACKAGES[suite]
    if suite == "costmap_buffers":
        return ["--worker", prefix / "lib" / PACKAGES[suite] / "costmap_buffers"]
    options = ["--state", fixture_state(suite, root)]
    if suite == "communication":
        ros = ["--cpp-ros", prefix / "bin/rpp_bench_ros_cpp", "--ros-transport", "tcp"]
        if phase != "tcp-fairness":
            ros.append("shm")
        if phase == "D6-streaming":
            return ros
        return [*options, *ros, "--cpp-rpp", prefix / "bin/rpp_bench_rpp_cpp"]
    return [*options, "--worker", prefix / "bin" / f"rpp_bench_{suite}"]


def run_suite(sequence, args, root, names):
    directory = HERE / args.suite
    setup = ["bash", directory / "setup.sh", "--root", root]
    if args.suite == "communication" and args.native_python:
        setup.append("--native-python")
    if not sequence.run("setup", setup, launcher=True):
        sequence.log(f"Skipping {args.suite} measurements because setup failed.")
        return
    environment = ["bash", HERE / "with_environment.sh", root / "install/setup.bash"]
    if getattr(args, "tcp_fairness", False):
        phases = {"tcp-fairness": TCP_FAIRNESS}
    elif args.quick_only:
        phases = {"quick": QUICK[args.suite]}
    else:
        phases = {name: PHASES[args.suite][name] for name in names}
    if "D5-python" in phases:
        check = [*environment, "python3", "-c",
                 "from importlib.metadata import version\nfrom packaging.version import Version\n"
                 "if Version(version('pycapnp')) < Version('2.3.0'):\n"
                 "    raise SystemExit('D5 requires pycapnp 2.3.0 or later')"]
        if not sequence.run("check-python-view", check):
            sequence.log("Skipping D5-python because its dependency check failed.")
            del phases["D5-python"]

    for index, (name, options) in enumerate(phases.items()):
        if index:
            sequence.pause()
        if name == "faults":
            sequence.log("The external_loss case deliberately exits its own Python component host.")
        if args.suite == "communication" and args.startup_retries is not None:
            options = [*options, "--startup-retries", str(args.startup_retries)]
        launcher = list(environment)
        if name == "D5-python" and args.native_python:
            options = [*options, "--native-python"]
        if getattr(args, "large_payload_allocator", False):
            launcher.extend(["python3", "-m", "rpp_py.allocator"])
        sequence.run(name, [*launcher, "python3", "-u", directory / "run.py",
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
    sequence.finish()


if __name__ == "__main__":
    main()
