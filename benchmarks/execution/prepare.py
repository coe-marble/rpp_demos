"""Register the execution plugins and materialize an isolated benchmark workspace."""

import argparse
import json
import os
from pathlib import Path
import shutil

from matrix import CASES


ROOT = Path(__file__).resolve().parent
LIBRARY = "execution_benchmarks"
PLUGINS = {"cpp": "ScalarCpp", "python": "ScalarPython", "group": "GroupCpp"}


def create_script(workspace, case):
    selected = {}
    for index, kind in enumerate(case.roots):
        slot = f"stage_{index}"
        name = f"{case.name}_{slot}"
        root = workspace.create_component(name, f"{LIBRARY}::{PLUGINS[kind]}")
        selected[slot] = [{"Id": root.id, "PluginName": root.plugin_name}]
        if kind != "group" or not case.parents:
            continue

        # Use the same component class at every level of the hierarchy sweep.
        # The language comparison uses the same scalar leaves as the flat case.
        child_kind = "group" if case.suite == "hierarchy" else "cpp"
        nodes = [root]
        for child, parent in enumerate(case.parents, 1):
            nodes.append(workspace.create_subcomponent(
                nodes[parent].folder, "children", f"{name}_child_{child}",
                f"{LIBRARY}::{PLUGINS[child_kind]}"))

    worker = "cpp/worker.cpp" if case.language == "cpp" else "python_worker.py"
    description = {
        "ScriptPath": str(ROOT / worker),
        "Language": case.language,
        "Spec": {slot: f"{LIBRARY}::Stage" for slot in selected},
        "ActiveConfiguration": "Default",
        "Configurations": {"Default": {"Components": selected}},
    }
    path = workspace.script_descriptions_path / f"{case.name}.json"
    path.write_text(json.dumps(description, indent=2), encoding="utf-8")
    return str(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--cpp-core", type=Path, help="Directory containing the RPP C++ libraries")
    args = parser.parse_args()
    state = args.state.expanduser().resolve()
    state.mkdir(parents=True, exist_ok=False)
    home = state / "home"
    home.mkdir()
    os.environ["RPP_HOME"] = str(home)
    settings = {"USE_ROS2_COMPILATION": True, "BUILD_TYPE": "Release"}
    if args.cpp_core:
        settings["RPP_CPP_CORE_PATH"] = str(args.cpp_core.expanduser().resolve())
    (home / "config.json").write_text(json.dumps(settings, indent=2), encoding="utf-8")

    # RPP reads its home during import. Never register in the user's registry.
    from rpp_plugin_registrator.library_manager import LibraryManager
    from rpp_orchestrator.workspace import Workspace

    library = Path(shutil.copytree(ROOT / LIBRARY, state / LIBRARY))
    manager = LibraryManager(init_anot_only=True)
    manager.register_plugin_library(library, link_register=True, build_type="Release")
    workspace = Workspace(state / "workspace", manager)
    workspace.ensure_layout()
    scripts = {case.name: create_script(workspace, case)
               for case in CASES.values() if case.roots}
    metadata = {"home": str(home), "workspace": str(workspace.root), "scripts": scripts}
    (state / "state.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    print(f"Prepared {len(scripts)} scripts in {state}")


if __name__ == "__main__":
    main()
