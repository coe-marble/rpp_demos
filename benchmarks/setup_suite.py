"""Prepare isolated fixtures and incrementally build the selected benchmark package."""

import argparse
import os
from pathlib import Path
import shlex
import subprocess
import sys


HERE = Path(__file__).resolve().parent
# Run the deliberate external-host loss last, after ordinary measurements.
PACKAGES = {
    "execution": "rpp_execution_benchmarks",
    "communication": "rpp_communication_benchmarks",
    "costmap_buffers": "rpp_costmap_buffer_benchmark",
    "replacement": "rpp_replacement_benchmarks",
}
SCHEMAS = {"execution": "stage", "communication": "transport", "replacement": "regulator"}
CLIENT_TYPES = {"execution": "Stage", "communication": "Endpoint", "replacement": "Regulator"}


def default_root(suite):
    names = {"all": "benchmarks", "communication": "communication-v2", "costmap_buffers": "costmap-buffers"}
    return Path.home() / ".cache" / ("rpp-" + names.get(suite, suite))


def suite_root(suite, master_root):
    # With no override, reuse existing standalone installations.
    return master_root / suite if master_root else default_root(suite)


def has_current_client(suite, state):
    header = (state / "home/interfaces/cpp/rpp_plugin_types" / f"{suite}_benchmarks"
              / f"{CLIENT_TYPES[suite]}_Adapter_Client.hpp")
    if not header.is_file():
        return False
    client = header.read_text(encoding="utf-8")
    if "rpp::wait_for_rpc_response" not in client:
        return False
    if suite == "communication":
        server = header.with_name("Endpoint_Adapter_Server.hpp")
        python_client = (state / "home/interfaces/python/rpp_plugin_types/communication_benchmarks"
                         / "Endpoint_AdapterClient.py")
        return (python_client.is_file()
                and "executor.owns_current_loop()" in python_client.read_text(encoding="utf-8")
                and "rpp::try_write_rpc_struct" in client and server.is_file()
                and "rpp::try_write_rpc_struct" in server.read_text(encoding="utf-8"))
    return True


def fixture_state(suite, root):
    state = root / "state"
    if suite not in CLIENT_TYPES:
        return state
    # The generated adapters are compiled during preparation, separately from
    # the worker. Keep old registrations intact for reproducing prior runs.
    if (state / "state.json").is_file() and not has_current_client(suite, state):
        return root / ("state-rpc-v4" if suite == "communication" else "state-rpc-v2")
    return state


def workspace_setup():
    if os.environ.get("RPP_WORKSPACE_SETUP"):
        return Path(os.environ["RPP_WORKSPACE_SETUP"]).expanduser().absolute()
    for parent in HERE.parents:
        setup = parent / "install/setup.bash"
        if setup.is_file():
            return setup
    # Standalone checkouts can also use an already sourced RPP overlay.
    return ""


def has_costmap_headers(directory):
    wrapper = directory / "rpp_schema/rpp_interfaces/CostmapSnapshot.hpp"
    schemas = ("rpp_interfaces/map/costmap", "rpp_interfaces/common/constants", "rpp_common/anot")
    return (wrapper.is_file() and "construct_with_borrowed" in wrapper.read_text(encoding="utf-8")
            and all((directory / f"capnp_gen/{schema}.capnp.c++").is_file() for schema in schemas))


def setup(suite, root, preview, native_python=False):
    directory = HERE / suite
    state = fixture_state(suite, root)
    prefix = workspace_setup()

    def run(*command):
        print(shlex.join([str(arg) for arg in command]), flush=True)
        if not preview:
            subprocess.run(["bash", HERE / "with_environment.sh", prefix, *command], check=True)

    print(f"Preparing {suite} under {root}", flush=True)
    if suite == "costmap_buffers":
        source = directory
        registry = Path(os.environ.get("RPP_HOME") or Path.home() / ".rpp").expanduser()
        headers = Path(os.environ.get("RPP_INTERFACES_CPP_DIR") or registry / "interfaces/cpp").expanduser()
        if not has_costmap_headers(headers):
            # Generate missing interfaces in the benchmark cache only.
            headers = state / "home/interfaces/cpp"
            if not has_costmap_headers(headers):
                run("python3", directory / "prepare.py", "--state", state)
        generated = f"-DRPP_INTERFACES_CPP_DIR={headers.absolute()}"
    else:
        source = directory / "ros2"
        if not state.exists():
            run("python3", directory / "prepare.py", "--state", state)
        if not preview:
            schema = state / "home/interfaces/cpp/capnp_gen" / f"{suite}_benchmarks" / (
                SCHEMAS[suite] + ".capnp.c++")
            if not (state / "state.json").is_file() or not schema.is_file():
                raise SystemExit(f"Incomplete or mismatched {suite} state at {state}. "
                                 "Select a fresh --root to prepare this suite.")
            if not has_current_client(suite, state):
                raise SystemExit(f"Outdated RPC adapter in {state}. "
                                 "Use matching rpp_cpp and rpp_plugin_registrator installations.")
        generated = f"-DRPP_BENCH_HOME={state / 'home'}"

    extra = []
    if suite == "communication":
        extra.append("-DRPP_BENCH_NATIVE_PYTHON=" + ("ON" if native_python else "OFF"))
    run("colcon", "--log-base", root / "log", "build", "--base-paths", source,
        "--build-base", root / "build", "--install-base", root / "install",
        "--packages-select", PACKAGES[suite], "--cmake-args", "-DBUILD_TESTING=OFF",
        "-DCMAKE_BUILD_TYPE=Release", generated, *extra)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=["all", *PACKAGES])
    parser.add_argument("--root", type=Path, help="Cache directory (one child per suite for the master)")
    parser.add_argument("--native-python", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="Print setup steps without changing files")
    args = parser.parse_args()
    root = args.root.expanduser().absolute() if args.root else None
    if args.suite == "all":
        for suite in PACKAGES:
            setup(suite, suite_root(suite, root), args.dry_run, args.native_python)
    else:
        setup(args.suite, root or default_root(args.suite), args.dry_run, args.native_python)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
