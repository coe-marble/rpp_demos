"""Drive five-stage RPP pipelines with a Python script and optional C++ host."""

import argparse
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "communication"))
from measurement import wait_file, write_json


def measure(config, stages, remote):
    directory = Path(config["directory"])
    seed = config["seed_value"]
    batch = range(config["batch_size"])
    samples = [None] * config["batches"]

    def invoke(value):
        for stage in stages:
            value = stage.step(value)
        return value

    def run_batch(value):
        for _ in batch:
            value = invoke(value)
        return value

    if invoke(seed) != config["expected_first"]:
        raise RuntimeError("Wrong preflight result")
    value = seed
    for _ in range(config["warmup_batches"]):
        value = run_batch(value)
    if value != config["expected_warmup"]:
        raise RuntimeError("Wrong warmup result")
    write_json(directory / "ready.json", {"adapted_slots": remote})
    wait_file(directory / "go")

    value = seed
    for index in range(len(samples)):
        start = time.monotonic_ns()
        value = run_batch(value)
        end = time.monotonic_ns()
        samples[index] = {"elapsed_ns": end - start, "value": value}
    write_json(directory / "done.json", {"value": value})
    wait_file(directory / "release")
    write_json(directory / "samples.json", samples)


def run(config):
    state = json.loads(Path(config["state"]).read_text(encoding="utf-8"))
    os.environ["RPP_HOME"] = state["home"]
    from rpp_plugin_registrator.library_manager import LibraryManager
    from rpp_py.build_requests import ScriptDescriptionPath, ScriptRequest
    from rpp_py.context_builder import ComponentRuntimeBuilder
    from rpp_py.data_manager import DataManager
    from rpp_py.logger import LoggerOptions, LogLevel, RppLogger

    manager = LibraryManager(rpp_home=Path(state["home"]))
    builder = ComponentRuntimeBuilder(
        logger=RppLogger(LoggerOptions(level=LogLevel.ERROR, name="execution")),
        data_manager=DataManager(library_manager=manager, workspace_path=state["workspace"]))
    if config["rpc_calls"]:
        builder.register_external_component_server("cpp", config["worker"])
    request = ScriptRequest(ScriptDescriptionPath(state["scripts"][config["case"]]))
    script = builder.build_script(request)
    try:
        script.configure().require_success("configure script")
        context = script.get_context()
        context.activate_subcomponents().require_success("activate stages")
        slots = [f"stage_{index}" for index in range(len(config["roots"]))]
        # The context's get_subcomponent_instance convenience method accepts
        # native Python only. A slot view exposes either implementation.
        views = [context.get_subcomponent_context(slot) for slot in slots]
        remote = [slot for slot, view in zip(slots, views) if not view.is_native()]
        expected = [slot for slot, kind in zip(slots, config["roots"]) if kind != "python"]
        if remote != expected:
            raise RuntimeError(f"Expected adapted slots {expected}, found {remote}")
        if not all(view.is_active() for view in views):
            raise RuntimeError("Expected an active stage in every slot")
        measure(config, [view.get_instance() for view in views], remote)
        context.deactivate_subcomponents().require_success("deactivate stages")
        script.cleanup().require_success("clean up stages")
    finally:
        script.close().require_success("close script")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    run(json.loads(parser.parse_args().config.read_text(encoding="utf-8")))
