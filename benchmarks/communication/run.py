"""Run the matched RPP/ROS matrix. Never builds, registers, or installs software."""

import argparse
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import time
import uuid

import fastdds_profiles
import tcp_buffers
from measurement import write_json
from process_support import (
    await_phase, cpu_delta, cpu_snapshot, pause_between_blocks, results_directory, stop)
from provenance import loaded_artifacts, run_environment
from report import summarize, write_report


ROOT = Path(__file__).resolve().parent
CASES = {
    "cpp_native": ("cpp", "cpp", "native"),
    "python_native": ("python", "python", "native"),
    "cpp_subprocess": ("cpp", "cpp", "subprocess"),
    "python_subprocess": ("python", "python", "subprocess"),
    "cpp_to_python": ("cpp", "python", "subprocess"),
    "python_to_cpp": ("python", "cpp", "subprocess"),
}

# ``sensor`` matches ROS SensorDataQoS: volatile, best-effort, keep-last five.
ROS_QOS_MODES = {
    "reliable": {"reliability": "reliable", "qos_depth": 64},
    "sensor": {"reliability": "best_effort", "qos_depth": 5},
}


class StartupTimeout(TimeoutError):
    """The watchdog expired before the runner released the timed workload."""

    def __init__(self, message, *, retryable=True):
        super().__init__(message)
        self.retryable = retryable


def await_worker_phase(path, processes, deadline, tcp_port):
    try:
        await_phase(path, processes, deadline)
    except TimeoutError as error:
        # Inspect the pair before ExitStack stops the workers and closes the sockets.
        queues = fastdds_profiles.stalled_tcp_queues(tcp_port) if tcp_port else None
        message = str(error)
        if queues:
            write_json(path.parent / "tcp_stall.json", {"waiting_for": path.name, "queues": queues})
            message += " (Fast DDS TCP zero-window probes on both endpoints, see tcp_stall.json)"
        if path.name == "ready.json":
            raise StartupTimeout(message, retryable=not queues) from error
        if queues:
            raise TimeoutError(message) from error
        raise


def command(config, config_path, args, *, echo=False):
    language = config["receiver"] if echo else config["sender"]
    if language == "python":
        result = [sys.executable, str(ROOT / "python_worker.py")]
    else:
        executable = args.cpp_rpp if config["backend"] == "rpp" else args.cpp_ros
        resolved = shutil.which(executable)
        if resolved is None:
            raise FileNotFoundError(f"Cannot find {executable}; build/source the benchmark package first")
        result = [resolved]
    result.extend(["--config", str(config_path)])
    if echo:
        result.append("--echo")
    return result


def run_case(config, args):
    directory = Path(config["directory"])
    directory.mkdir()
    config_path = directory / "config.json"
    write_json(config_path, config)
    with ExitStack() as stack:
        processes = []
        child_env = os.environ.copy()
        if config["backend"] == "rpp":
            state = json.loads(Path(config["state"]).read_text(encoding="utf-8"))
            child_env["RPP_HOME"] = state["home"]
        commands = []
        roles = [True, False] if config["backend"] == "ros2" and config["placement"] == "subprocess" else [False]
        transport = config.get("ros_transport")
        port = fastdds_profiles.loopback_port() if transport == "tcp" else None
        for echo in roles:
            if transport:
                child_env = fastdds_profiles.environment(
                    directory, transport, port, echo,
                    non_blocking_send=config.get("tcp_non_blocking_send", False),
                    buffer_bytes=config.get("tcp_buffer_bytes", fastdds_profiles.TCP_BUFFER_BYTES))
            cmd = command(config, config_path, args, echo=echo)
            commands.append(cmd)
            stream = stack.enter_context((directory / ("echo.log" if echo else "worker.log")).open("w"))
            process = subprocess.Popen(cmd, stdout=stream, stderr=subprocess.STDOUT,
                                       env=child_env, start_new_session=True)
            stack.callback(stop, process)
            processes.append(process)
        write_json(directory / "commands.json", commands)
        ready_deadline = time.monotonic() + args.startup_timeout + args.warmup + args.watchdog_slack
        await_worker_phase(directory / "ready.json", processes, ready_deadline, port)
        ready = json.loads((directory / "ready.json").read_text(encoding="utf-8"))
        if any(ready.get(key) != config[key] for key in ("version", "protocol", "buffer_policy")):
            raise RuntimeError("Worker contract mismatch. Rebuild and source the benchmark package.")
        if len(processes) == 2:
            receiver = json.loads((directory / "receiver.json").read_text(encoding="utf-8"))
            if any(receiver[key] != ready[key] for key in ("version", "protocol", "rmw")):
                raise RuntimeError("ROS receiver has a different version, protocol or RMW")
        if transport:
            if ready.get("rmw") != "rmw_fastrtps_cpp":
                raise RuntimeError("Transport comparison requires rmw_fastrtps_cpp")
            fastdds_profiles.verify(processes, transport, port)
            ready["transport"] = fastdds_profiles.TRANSPORTS[transport]
        roots = [process.pid for process in processes]
        if config.get("tcp_fairness"):
            # Inspect the actual worker sockets after warmup and before either
            # the CPU snapshot or the timed release. Never infer sizes from XML.
            evidence = tcp_buffers.observe(roots, port, config.get("tcp_buffer_bytes"))
            write_json(directory / "tcp_buffers.json", evidence)
            ready["tcp_buffers"] = evidence
            if not evidence["verified"]:
                print(f"  TCP buffers unverified: {evidence['reason']}", flush=True)
        if transport or config.get("tcp_fairness"):
            write_json(directory / "ready.json", ready)
        write_json(directory / "artifacts.json", loaded_artifacts(roots))
        before = cpu_snapshot(roots)
        cpu_begin = time.monotonic()
        (directory / "go").touch()
        done_deadline = time.monotonic() + args.duration + config["drain_s"] + args.watchdog_slack
        await_worker_phase(directory / "done.json", processes, done_deadline, port)
        after = cpu_snapshot(roots)
        cpu_elapsed = time.monotonic() - cpu_begin
        cpu = cpu_delta(before, after, cpu_elapsed)
        cpu["sender_pid"] = processes[-1].pid
        write_json(directory / "cpu.json", cpu)
        (directory / "release").touch()
        # A separate stream receiver exports its own trace after the snapshot.
        exporting = processes if config["protocol"] == "stream" else processes[-1:]
        for worker in exporting:
            worker.wait(timeout=args.startup_timeout)
            if worker.returncode != 0:
                raise RuntimeError(f"Worker exited {worker.returncode}. Inspect worker.log and echo.log")
    result = summarize(directory)
    write_json(directory / "summary.json", result)
    return result


def collect_case(config, args, retries, failures):
    """Keep every attempt, but never replace a measured failure with a better run."""
    directory = Path(config["directory"])
    for attempt in range(args.startup_retries + 1):
        try:
            result = run_case(config, args)
        except Exception as error:
            if isinstance(error, StartupTimeout) and error.retryable and attempt < args.startup_retries:
                # ExitStack has stopped both workers. New paths and topics
                # prevent stale signals or late replies from crossing attempts.
                next_directory = directory.with_name(f"{directory.name}-retry-{attempt + 1}")
                retries.append({"config": config, "error": str(error),
                                "retry_directory": str(next_directory)})
                write_json(directory.parent / "retries.json", retries)
                print(f"  {error}. Retrying startup {attempt + 1}/{args.startup_retries}", flush=True)
                config = dict(config, directory=str(next_directory), topic="/rpp_benchmark_" + uuid.uuid4().hex)
                continue
            failures.append({"config": config, "error": str(error),
                             "startup_timeout": isinstance(error, StartupTimeout)})
            print(f"  FAILED: {error}", file=sys.stderr, flush=True)
            return None
        if result["successful"] == 0:
            failures.append({"config": config, "error": "No successful measured deliveries"})
        return result


def validate_communication_state(args, parser):
    if not args.state:
        parser.error("RPP requires --state pointing to the directory created by communication/prepare.py")
    manifest = args.state.expanduser().resolve() / "state.json"
    try:
        state = json.loads(manifest.read_text(encoding="utf-8"))
        scripts = state["scripts"]
        if "async" in args.rpp_python_mode:
            adapter = (Path(state["home"]) / "interfaces/python/rpp_plugin_types/communication_benchmarks"
                       / "Endpoint_AdapterClient.py")
            if "executor.owns_current_loop()" not in adapter.read_text(encoding="utf-8"):
                raise ValueError("Regenerate the Python async adapter with a fresh --state")
        if any("cpp" in CASES[case][:2] and CASES[case][2] == "subprocess" for case in args.case):
            adapters = Path(state["home"]) / "interfaces/cpp/rpp_plugin_types/communication_benchmarks"
            for side in ("Server", "Client"):
                header = adapters / f"Endpoint_Adapter_{side}.hpp"
                if "rpp::try_write_rpc_struct" not in header.read_text(encoding="utf-8"):
                    raise ValueError(f"Regenerate {header.name} for RPC borrowing with a fresh --state")
        # Both suites have a python_native script. Only the communication
        # script has a source endpoint, so checking its name alone is unsafe.
        for case in args.case:
            sender, receiver, placement = CASES[case]
            name = f"{sender}_{placement}"
            if name not in scripts:
                raise ValueError(f"Missing script '{name}'")
            script = json.loads(Path(scripts[name]).read_text(encoding="utf-8"))
            slots = ("source", "responder") if placement == "native" else ("source",)
            for slot in slots:
                if script["Spec"].get(slot) != "communication_benchmarks::Endpoint":
                    raise ValueError(f"{name} requires a communication endpoint in slot '{slot}'")
            if placement == "subprocess" and receiver not in state["responders"]:
                raise ValueError(f"Missing {receiver} responder")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        parser.error(f"Cannot use {manifest} for communication benchmarks ({error}). "
                     "Pass --state from communication/prepare.py. The execution suite uses a different state.")


def variants(args, parser):
    # Sensor QoS describes a one-way workload. It never adds a best-effort
    # echo to an RPC table or duplicates the reliable RPP baseline.
    reliable = "reliable" in args.ros_qos
    protocols = args.ros_protocol
    if protocols is None:
        protocols = ["service", "topics"] if reliable else []
        if "sensor" in args.ros_qos:
            protocols.append("stream")
    if not reliable and any(protocol != "stream" for protocol in protocols):
        parser.error("Request/reply requires reliable QoS")
    if "sensor" in args.ros_qos and "stream" not in protocols:
        parser.error("Sensor QoS requires the stream protocol")
    request_reply = any(protocol != "stream" for protocol in protocols)
    backends = args.backend or (["rpp", "ros2"] if request_reply else ["ros2"])
    if "rpp" in backends and not request_reply:
        parser.error("The RPP endpoint exposes request/reply only. Use --backend ros2 for streams")
    if "rpp" in backends and not args.plan:
        validate_communication_state(args, parser)
    choices = []
    if "rpp" in backends:
        choices.append(("rpp", "rpc", {}))
    if "ros2" in backends:
        for protocol in protocols:
            modes = ["reliable"]
            if protocol == "stream":
                modes = args.ros_qos if args.ros_protocol else ["sensor"]
            for mode in modes:
                qos = dict(ROS_QOS_MODES[mode], ros_qos=mode)
                if protocol == "service":
                    qos["qos_depth"] = 10  # Default ROS services profile.
                choices.append(("ros2", protocol, qos))
    return choices


def workloads(args, parser):
    profiles = json.loads(args.profiles.read_text(encoding="utf-8"))
    selected = args.profile or list(profiles)
    if not selected:
        parser.error("Select at least one profile")
    for name in selected:
        if name not in profiles or not re.fullmatch(r"[a-zA-Z0-9_.-]+", name):
            parser.error(f"Invalid or unknown profile {name}")
        size = profiles[name].get("payload_bytes")
        if type(size) is not int or not 0 <= size <= 64 * 1024 * 1024:
            parser.error(f"{name} requires an integer payload_bytes between 0 and 64 MiB")
        for rate in args.rate_hz or [profiles[name].get("rate_hz")]:
            if (type(rate) not in (int, float) or not math.isfinite(rate)
                    or not 0 < rate <= 1e6 or rate * args.duration > 10_000_000):
                parser.error(f"{name} requires positive Hz up to 1 MHz and at most 10M slots")
            yield name, size, float(rate)


def make_plan(args, parser, output):
    methods = variants(args, parser)
    loads = list(workloads(args, parser))
    randomizer = random.Random(args.seed)
    cpp_server = shutil.which(args.cpp_rpp) or args.cpp_rpp
    state = str(args.state.expanduser().resolve() / "state.json") if args.state else None
    plan = []
    for repeat in range(1, args.repeats + 1):
        block = []
        for case in args.case:
            sender, receiver, placement = CASES[case]
            for name, size, rate in loads:
                for policy in args.buffer_policy:
                    for backend, method, qos in methods:
                        protocol = "direct" if backend == "rpp" and placement == "native" else method
                        drain = args.drain if protocol == "stream" else 0
                        label = f"{backend}-{protocol}-{qos.get('ros_qos', 'default')}"
                        directory = f"{label}-{case}-{name}-{rate}Hz-{policy}-{repeat}"
                        config = dict(
                            version=2, backend=backend, protocol=protocol, case=case, profile=name,
                            payload_bytes=size, rate_hz=rate, buffer_policy=policy, repeat=repeat,
                            sender=sender, receiver=receiver, placement=placement,
                            duration_s=args.duration, warmup_s=args.warmup, drain_s=drain,
                            startup_timeout_s=args.startup_timeout, watchdog_slack_s=args.watchdog_slack,
                            reply_timeout_s=None if protocol == "stream" else args.reply_timeout,
                            receiver_timeout_s=(2 * args.startup_timeout + args.warmup + args.duration
                                                + drain + 2 * args.watchdog_slack),
                            cpp_server=cpp_server, python_server=str(ROOT / "python_server.py"),
                            topic="/rpp_benchmark_" + uuid.uuid4().hex,
                            state=state, directory=str(output / directory), **qos)
                        if args.tcp_fairness:
                            config["tcp_fairness"] = True
                            if backend == "ros2":
                                # Expand only the service. One standard RPP measurement
                                # is shared by all three comparisons within this block.
                                for suffix, size_bytes, nonblocking in fastdds_profiles.TCP_FAIRNESS_PROFILES:
                                    block.append(dict(config, ros_transport="tcp", tcp_buffer_bytes=size_bytes,
                                                      tcp_non_blocking_send=nonblocking,
                                                      directory=str(output / (directory + "-tcp-" + suffix))))
                                continue
                        if backend == "ros2" and placement == "subprocess":
                            for transport in args.ros_transport:
                                block.append(dict(config, ros_transport=transport,
                                                  directory=str(output / (directory + "-" + transport))))
                            continue
                        if protocol != "rpc" or sender != "python":
                            block.append(config)
                            continue
                        if args.native_python or args.native_borrow:
                            modes = ("native-copy", "native-borrow") if args.native_python else ("native-borrow",)
                            for variant in modes:
                                block.append(dict(config, python_mode=variant, reply_access="view",
                                                  directory=str(output / (directory + "-" + variant))))
                        for mode in args.rpp_python_mode:
                            suffix = "-async" if mode == "async" else ""
                            for access in (("bytes", "view") if args.include_python_view else ("bytes",)):
                                path = directory + suffix + ("-view" if access == "view" else "")
                                block.append(dict(config, python_mode=mode, reply_access=access,
                                                  directory=str(output / path)))
        randomizer.shuffle(block)
        plan.extend(block)
    return plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, help="Directory created by prepare.py; needed for RPP")
    parser.add_argument("--output", type=Path, required=True, help="Results directory, numbered if taken")
    parser.add_argument("--backend", nargs="+", choices=("rpp", "ros2"))
    parser.add_argument("--case", nargs="+", choices=tuple(CASES), default=list(CASES))
    parser.add_argument("--profiles", type=Path, default=ROOT / "profiles.json")
    parser.add_argument("--profile", nargs="+", help="Profile names; default: every profile")
    parser.add_argument("--rate-hz", type=float, nargs="+", help="Sweep these rates for each selected payload")
    native = parser.add_mutually_exclusive_group()
    native.add_argument("--native-python", action="store_true",
                        help="Include native copy and borrowed requests for remote Python RPC")
    native.add_argument("--native-borrow", action="store_true",
                        help="Include just the native borrowed request experiment")
    parser.add_argument("--rpp-python-mode", nargs="+", choices=("sync", "async"), default=["sync"],
                        help="Python subprocess RPC modes to compare (default: sync)")
    parser.add_argument("--include-python-view", action="store_true",
                        help="Also validate RPP Python RPC responses through a borrowed pycapnp view")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--block-cooldown", type=float, default=0,
                        help="Idle seconds between complete randomized repetition blocks")
    parser.add_argument("--duration", type=float, default=10)
    parser.add_argument("--warmup", type=float, default=2)
    parser.add_argument("--reply-timeout", type=float, default=2,
                        help="Non-preemptive reply budget in seconds, scored for both backends")
    parser.add_argument("--drain", type=float, default=0.2, help="Stream drain in seconds")
    parser.add_argument("--buffer-policy", nargs="+", choices=("reuse", "fresh"), default=["reuse"])
    parser.add_argument("--ros-protocol", nargs="+", choices=("service", "topics", "stream"),
                        help="Defaults to services and topic echoes for reliable, streams for sensor")
    parser.add_argument("--startup-timeout", type=float, default=30)
    parser.add_argument("--startup-retries", type=int, default=3,
                        help="Extra attempts after a pre-measurement watchdog timeout (default 3)")
    parser.add_argument("--watchdog-slack", type=float, default=15)
    parser.add_argument("--ros-transport", nargs="+", choices=tuple(fastdds_profiles.TRANSPORTS),
                        default=["tcp"], help="Fast DDS transports for separate ROS processes")
    parser.add_argument("--tcp-fairness", action="store_true",
                        help="Pair standard RPP RPC with three Fast DDS TCP service profiles")
    parser.add_argument("--ros-qos", nargs="+", choices=tuple(ROS_QOS_MODES),
                        default=["reliable"], help="Sensor QoS is only used for one-way streams")
    parser.add_argument("--cpp-rpp", default="rpp_bench_rpp_cpp")
    parser.add_argument("--cpp-ros", default="rpp_bench_ros_cpp")
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--plan", action="store_true", help="Print cases without launching endpoints")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("CPU accounting currently requires Linux /proc")
    for name in ("duration", "reply_timeout", "startup_timeout", "watchdog_slack"):
        if not math.isfinite(getattr(args, name)) or getattr(args, name) <= 0:
            parser.error(f"{name} must be positive and finite")
    if not math.isfinite(args.warmup) or args.warmup < 0 or args.repeats < 1:
        parser.error("warmup must be nonnegative and repeats must be positive")
    if args.startup_retries < 0:
        parser.error("--startup-retries must be nonnegative")
    for name in ("drain", "block_cooldown"):
        if not math.isfinite(getattr(args, name)) or getattr(args, name) < 0:
            parser.error(f"{name} must be nonnegative and finite")
    for name in ("backend", "case", "profile", "rate_hz", "ros_protocol", "ros_qos", "ros_transport", "buffer_policy", "rpp_python_mode"):
        values = getattr(args, name)
        if values and len(set(values)) != len(values):
            parser.error(f"Repeated {name} values would duplicate a condition")
    if args.tcp_fairness:
        if (args.ros_transport != ["tcp"] or args.ros_protocol != ["service"]
                or set(args.backend or ["ros2", "rpp"]) != {"ros2", "rpp"}
                or any(CASES[case][2] != "subprocess" for case in args.case)
                or args.native_python or args.native_borrow or args.include_python_view
                or args.rpp_python_mode != ["sync"]):
            parser.error("--tcp-fairness requires --ros-protocol service, subprocess cases, "
                         "both backends, TCP only and standard RPP clients")
    output = args.output.expanduser().absolute()
    plan = make_plan(args, parser, output)
    tcp_limits = fastdds_profiles.configure_tcp(plan)
    if args.tcp_fairness and not args.plan:
        try:
            fastdds_profiles.require_fairness_limits(tcp_limits)
        except ValueError as error:
            parser.error(str(error))
    if (args.native_python or args.native_borrow) and not any(
            c.get("python_mode") == "native-borrow" for c in plan):
        parser.error("Native Python experiments require a remote Python RPC sender")
    if "async" in args.rpp_python_mode and not any(c.get("python_mode") == "async" for c in plan):
        parser.error("async mode needs an RPP subprocess case with a Python sender")
    if args.include_python_view and not any(case.get("reply_access") == "view" for case in plan):
        parser.error("--include-python-view needs an RPP subprocess case with a Python sender")
    if args.plan:
        results_directory(output, plan, preview=True)
        print(json.dumps(plan, indent=2))
        return
    metadata = run_environment(args, plan)
    metadata["startup_retries"] = args.startup_retries
    if tcp_limits:
        metadata["ros_subprocess"]["tcp_buffer_limits"] = tcp_limits
        if args.tcp_fairness:
            print(f"TCP fairness: {tcp_limits}. Inspect tcp_buffers.json for kernel measurements.", flush=True)
        elif any(case.get("tcp_non_blocking_send") for case in plan):
            print(f"Fast DDS TCP buffer request {tcp_limits['requested_buffer_bytes']} bytes exceeds "
                  f"host limits (wmem_max={tcp_limits['wmem_max']}, rmem_max={tcp_limits['rmem_max']}). "
                  "Using non-blocking sends for ROS TCP request/reply. Reliable DDS may need "
                  "to retransmit fragments.", flush=True)
    if args.include_python_view:
        # Earlier releases leak the owner for each get_data_as_view() call.
        from packaging.version import Version
        installed = metadata["packages"]["pycapnp"]
        if not installed or Version(installed) < Version("2.3.0"):
            parser.error("--include-python-view requires pycapnp 2.3.0 or later")
    output = results_directory(output, plan)
    print(f"Results directory {output}", flush=True)
    write_json(output / "environment.json", metadata)
    write_json(output / "plan.json", plan)
    results, failures, retries = [], [], []
    for index, config in enumerate(plan, 1):
        qos_label = f" {config['ros_qos']}" if config.get("ros_qos") else ""
        if config.get("ros_transport"):
            qos_label += f" {config['ros_transport']}"
        if "tcp_buffer_bytes" in config:
            policy = "non-blocking" if config["tcp_non_blocking_send"] else "blocking"
            qos_label += f" {config['tcp_buffer_bytes'] // 1024} KiB {policy}"
        access = f" {config['python_mode']} {config['reply_access']}" if config.get("reply_access") else ""
        label = (f"{config['backend']} {config['protocol']}{access}{qos_label} {config['case']} "
                 f"{config['profile']} {config['rate_hz']:g} Hz {config['buffer_policy']} #{config['repeat']}")
        print(f"[{index}/{len(plan)}] {label}", flush=True)
        result = collect_case(config, args, retries, failures)
        if result is not None:
            results.append(result)
        write_json(output / "failures.json", failures)
        if index < len(plan) and plan[index]["repeat"] == config["repeat"]:
            continue
        write_report(output, results)
        pause_between_blocks(plan, index, args.block_cooldown)
    print(f"Results: {output / 'report.html'} (Markdown: {output / 'report.md'})")
    print(f"{len(plan)} planned runs, {len(results)} exported, {len(failures)} failed, "
          f"{len(retries)} startup retries.", flush=True)
    incomplete_verification = False
    if args.tcp_fairness:
        verified = sum(result["endpoint"]["tcp_buffers"]["verified"] for result in results)
        incomplete_verification = verified < len(results)
        print(f"Verified TCP socket observations: {verified}/{len(plan)} planned runs.")
        if incomplete_verification:
            print("Incomplete socket verification. See tcp_buffers.json in unverified run directories.",
                  file=sys.stderr)
    if failures:
        print(f"See {output / 'failures.json'}", file=sys.stderr)
    if failures or incomplete_verification:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
