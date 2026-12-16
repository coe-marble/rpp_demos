"""Generate costmap wrappers locally when the configured registry lacks them."""

import argparse
import json
import os
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    state = args.state.expanduser().resolve()
    home = state / "home"
    if state.exists():
        parser.error(f"Cannot replace existing state at {state}. Choose a new benchmark root.")
    from ament_index_python.packages import get_package_share_directory

    interfaces = Path(get_package_share_directory("rpp_interfaces"))
    home.mkdir(parents=True)
    os.environ["RPP_HOME"] = str(home)
    (home / "config.json").write_text(json.dumps({
        "USE_ROS2_COMPILATION": True, "BUILD_TYPE": "Release"}), encoding="utf-8")

    # The registrator resolves its home on import. Do not write to the user's
    # normal registry, even when its generated wrappers are out of date.
    from rpp_plugin_registrator.library_manager import LibraryManager

    manager = LibraryManager(rpp_home=home, init_anot_only=True)
    manager.register_plugin_library(interfaces, build_type="Release")


if __name__ == "__main__":
    main()
