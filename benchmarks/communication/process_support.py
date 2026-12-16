"""Linux process accounting and worker coordination shared by benchmark suites."""

import importlib.metadata
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parent


def results_directory(requested, plan=None, *, preview=False):
    """Reserve a new results directory, keeping prior runs and plans intact."""
    requested = Path(requested).expanduser().absolute()
    if not requested.name:
        raise ValueError("Choose a results directory below the filesystem root")
    if not preview:
        requested.parent.mkdir(parents=True, exist_ok=True)
    candidate = requested
    number = 1
    while True:
        if preview:
            if not candidate.exists() and not candidate.is_symlink():
                break
        else:
            # mkdir is the reservation. Two launchers can request the same name.
            try:
                candidate.mkdir()
                break
            except FileExistsError:
                pass
        number += 1
        candidate = requested.with_name(f"{requested.name} ({number})")

    # A worker must use the exact directory the runner reserved, even when
    # another invocation claimed the original name after planning.
    for row in plan or ():
        row["directory"] = str(candidate / Path(row["directory"]).name)
    return candidate


def pause_between_blocks(plan, completed, seconds):
    """Pause only after the workers and reports for a repetition have finished."""
    if not seconds or completed == len(plan):
        return
    repetition = plan[completed - 1]["repeat"]
    if plan[completed]["repeat"] != repetition:
        print(f"Repetition {repetition} finished. Cooling down for {seconds:g} s.", flush=True)
        time.sleep(seconds)


def proc_tree(roots):
    """Enumerate children from every thread, including RPP's RPC executor."""
    pending = list(roots)
    seen = set()
    while pending:
        pid = pending.pop()
        if pid in seen:
            continue
        seen.add(pid)
        for path in Path(f"/proc/{pid}/task").glob("*/children"):
            try:
                pending.extend(int(child) for child in path.read_text().split())
            except (FileNotFoundError, ProcessLookupError):
                continue
    return seen


def cpu_snapshot(roots):
    snapshot = {}
    for pid in proc_tree(roots):
        try:
            text = Path(f"/proc/{pid}/stat").read_text()
            fields = text[text.rfind(")") + 2:].split()
            # Remaining fields start at Linux stat field 3 (state).
            snapshot[(pid, int(fields[19]))] = {
                "ticks": int(fields[11]) + int(fields[12]),
                "parent_pid": int(fields[1]),
                "command": text[text.find("(") + 1:text.rfind(")")],
            }
        except (FileNotFoundError, ProcessLookupError):
            continue
    return snapshot


def cpu_delta(before, after, elapsed):
    complete = before.keys() == after.keys()
    ticks_per_second = os.sysconf("SC_CLK_TCK")
    processes = [{"pid": pid, "command": after[(pid, start)]["command"],
                  "parent_pid": after[(pid, start)]["parent_pid"],
                  "cpu_s": (after[(pid, start)]["ticks"] - before[(pid, start)]["ticks"]) / ticks_per_second}
                 for pid, start in sorted(before.keys() & after.keys())]
    total = sum(process["cpu_s"] for process in processes)
    return {"complete": complete, "processes": processes,
            "process_count": len(processes) if complete else None,
            "cpu_s": total if complete else None,
            "sample_window_s": elapsed, "percent_one_core": total * 100 / elapsed if complete else None,
            "resolution_s": 1 / ticks_per_second,
            "note": "Endpoint process tree changed during measurement" if not complete else ""}


def stop(process):
    # Each root owns a process group, including any RPP component servers.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=3)


def await_phase(path, processes, deadline):
    while not path.exists():
        for process in processes:
            if process.poll() is not None:
                raise RuntimeError(f"Endpoint {process.pid} exited ({process.returncode}); inspect worker.log/echo.log")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Benchmark watchdog waiting for {path.name}")
        time.sleep(0.005)


def environment():
    packages = {}
    for package in ("rpp-common", "rpp-py", "rpp-plugin-registrator", "rpp-orchestrator", "pycapnp", "rclpy"):
        try:
            packages[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            packages[package] = None
    result = {"platform": platform.platform(), "machine": platform.machine(),
              "python": sys.version, "python_executable": sys.executable,
              "logical_cpus": os.cpu_count(), "affinity": sorted(os.sched_getaffinity(0)),
              "packages": packages,
              "environment": {name: os.environ.get(name) for name in (
                  "ROS_DISTRO", "RMW_IMPLEMENTATION", "ROS_DOMAIN_ID", "ROS_LOCALHOST_ONLY",
                  "CYCLONEDDS_URI", "FASTRTPS_DEFAULT_PROFILES_FILE", "FASTDDS_DEFAULT_PROFILES_FILE")}}
    cpuinfo = Path("/proc/cpuinfo").read_text()
    result["cpu_model"] = next((line.split(":", 1)[1].strip() for line in cpuinfo.splitlines()
                                if line.startswith("model name")), None)
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT,
                              capture_output=True, text=True, check=False)
    result["demos_revision"] = revision.stdout.strip() if revision.returncode == 0 else None
    return result
