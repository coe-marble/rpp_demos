"""Record the source, generated code and binaries used by the experiment."""

from functools import lru_cache
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from process_support import environment, proc_tree


ROOT = Path(__file__).resolve().parent
PACKAGES = ("rpp_common", "rpp_cpp", "rpp_demos", "rpp_orchestrator",
            "rpp_plugin_registrator", "rpp_py")
SOURCE_SUFFIXES = {".py", ".cpp", ".hpp", ".h", ".c++", ".capnp", ".json", ".so",
                   ".msg", ".srv", ".cmake", ".xml"}


@lru_cache(maxsize=None)
def digest(path, size, modified_ns):
    # Stat information is part of the cache key so repeated launches of the
    # same binary don't require reading it again before each CPU snapshot.
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def fingerprint(path):
    stat = path.stat()
    return digest(path, stat.st_size, stat.st_mtime_ns)


def repositories():
    records = {}
    for package in PACKAGES:
        directory = ROOT.parents[2] / package
        if not (directory / ".git").exists() or not shutil.which("git"):
            records[package] = None
            continue

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=directory)

        revision = git("rev-parse", "HEAD").decode().strip()
        status = git("status", "--short", "--untracked-files=all").decode(errors="replace")
        changes = git("diff", "--binary", "HEAD")
        records[package] = {"revision": revision, "status": status.splitlines(),
                            "tracked_diff_sha256": hashlib.sha256(changes).hexdigest()}
    return records


def source_files(directory):
    for path in directory.rglob("*"):
        if (path.suffix in SOURCE_SUFFIXES or path.name in ("CMakeLists.txt", "flags.make")
                or ".so." in path.name) and path.is_file():
            yield path


def state_artifacts(state):
    # Only traverse the isolated registry and benchmark library. The results
    # directory can share a parent with the prepared state.
    paths = [state / "state.json"]
    for folder in ("home", "workspace", "communication_benchmarks"):
        paths.extend(source_files(state / folder))
    return {str(path.relative_to(state)): fingerprint(path) for path in sorted(paths)}


def run_environment(args, plan):
    record = environment()
    record.update(seed=args.seed, randomization="shuffle within repetition",
                  arguments=sys.argv[1:], repositories=repositories(),
                  profiles_sha256=fingerprint(args.profiles))
    for name in ("MALLOC_MMAP_THRESHOLD_", "MALLOC_TRIM_THRESHOLD_", "GLIBC_TUNABLES", "LD_PRELOAD",
                 "RMW_FASTRTPS_USE_QOS_FROM_XML", "RMW_FASTRTPS_PUBLICATION_MODE",
                 "ROS_AUTOMATIC_DISCOVERY_RANGE", "ROS_STATIC_PEERS", "ROS_SECURITY_ENABLE"):
        record["environment"][name] = os.environ.get(name)
    paths = [Path(sys.executable), *ROOT.glob("*.py"), *(ROOT / "cpp").glob("*.?pp"),
             ROOT / "ros2/CMakeLists.txt", ROOT / "ros2/msg/Packet.msg", ROOT / "ros2/srv/Echo.srv"]
    for name in ("FASTRTPS_DEFAULT_PROFILES_FILE", "FASTDDS_DEFAULT_PROFILES_FILE", "CYCLONEDDS_URI"):
        value = os.environ.get(name, "").removeprefix("file://")
        if value and not value.lstrip().startswith("<") and Path(value).is_file():
            paths.append(Path(value))
    transports = sorted({case["ros_transport"] for case in plan if case.get("ros_transport")})
    if transports:
        record["ros_subprocess"] = dict(rmw="rmw_fastrtps_cpp", transports=transports,
                                        profiles="sender.xml and receiver.xml per run")
    if "shm" in transports:
        paths.append(ROOT / "fastdds-shm-64m.xml")
    record["compile_commands"] = {}
    for backend, executable in (("ros2", args.cpp_ros), ("rpp", args.cpp_rpp)):
        if not any(case["backend"] == backend and "cpp" in (case["sender"], case["receiver"])
                   for case in plan):
            continue
        binary = shutil.which(executable)
        if binary:
            paths.append(Path(binary))
            commands = Path(binary).parent / "rpp_communication_compile_commands.json"
            record["compile_commands"][backend] = (
                json.loads(commands.read_text(encoding="utf-8")) if commands.is_file() else None)
    if any(case["backend"] == "rpp" for case in plan):
        state = args.state.expanduser().resolve()
        record["state_artifacts"] = state_artifacts(state)
        preparation = state / "preparation.json"
        record["preparation"] = (
            json.loads(preparation.read_text(encoding="utf-8")) if preparation.exists() else None)
        for package in ("rpp_py", "rpp_common", "rpp_plugin_registrator"):
            spec = importlib.util.find_spec(package)
            if spec and spec.submodule_search_locations:
                for location in spec.submodule_search_locations:
                    paths.extend(Path(location).rglob("*.py"))
    if any(case["backend"] == "ros2" and "python" in (case["sender"], case["receiver"])
           for case in plan):
        spec = importlib.util.find_spec("rpp_communication_benchmarks")
        if spec and spec.submodule_search_locations:
            for location in spec.submodule_search_locations:
                paths.extend(Path(location).rglob("*.py"))
    record["sha256"] = {str(path.absolute()): fingerprint(path) for path in sorted(set(paths))}
    return record


def loaded_artifacts(roots):
    """Fingerprint actual endpoint mappings outside the timed interval."""
    files = set()
    for pid in proc_tree(roots):
        proc = Path("/proc") / str(pid)
        files.add((proc / "exe").resolve(strict=True))
        for line in (proc / "maps").read_text().splitlines():
            fields = line.split(maxsplit=5)
            if len(fields) != 6 or not fields[5].startswith("/"):
                continue
            path = Path(fields[5])
            if ".so" in path.name and path.is_file() and any(
                    part in str(path).lower() for part in
                    ("rpp", "capnp", "libkj", "rmw", "rcl", "fastdds", "cyclonedds", "libddsc")):
                files.add(path)
    return {str(path): fingerprint(path) for path in sorted(files)}
