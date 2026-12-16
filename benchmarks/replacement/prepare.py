"""Register the replacement fixture in a new, isolated RPP home."""

import argparse
import json
import os
from pathlib import Path
import shutil


ROOT = Path(__file__).resolve().parent
LIBRARY = "replacement_benchmarks"


def prepare_script(workspace):
    plugins = {"cpp": "PiCpp", "python": "PiPython", "pair": "PairCpp",
               "reject": "RejectCpp", "unrelated": "UnrelatedCpp", "sibling": "PiCpp"}
    parts = {name: workspace.create_component(name, f"{LIBRARY}::{plugin}")
             for name, plugin in plugins.items()}
    for index in range(2):
        workspace.create_subcomponent(parts["pair"].folder, "children", f"axis_{index}",
                                      f"{LIBRARY}::PiCpp")

    # Keep one sibling alive while the owner repeatedly repopulates the option.
    sibling = parts["sibling"]
    slots = {"target": [], "sibling": [{"Id": sibling.id, "PluginName": sibling.plugin_name}]}
    description = {
        "ScriptPath": str(ROOT / "cpp/worker.cpp"),
        "Language": "cpp",
        "Spec": {"target": f"Option[{LIBRARY}::Regulator]", "sibling": f"{LIBRARY}::Regulator"},
        "ActiveConfiguration": "Default",
        "Configurations": {"Default": {"Components": slots}},
    }
    script = workspace.script_descriptions_path / "replacement.json"
    script.write_text(json.dumps(description, indent=2), encoding="utf-8")
    return {"script": str(script), "parts": {key: str(p.folder) for key, p in parts.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--cpp-core", type=Path)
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

    # These imports read RPP_HOME.
    from rpp_orchestrator.workspace import Workspace
    from rpp_plugin_registrator.library_manager import LibraryManager

    manager = LibraryManager(init_anot_only=True)
    library = Path(shutil.copytree(ROOT / LIBRARY, state / LIBRARY))
    manager.register_plugin_library(library, link_register=True, build_type="Release")
    workspace = Workspace(state / "workspace", manager)
    workspace.ensure_layout()
    data = prepare_script(workspace)
    data.update(home=str(home), workspace=str(workspace.root))
    (state / "state.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    print(f"Prepared replacement components in {state}")


if __name__ == "__main__":
    main()
