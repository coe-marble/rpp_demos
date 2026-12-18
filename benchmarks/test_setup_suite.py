"""Fixture selection shared by setup and the worker commands."""

from pathlib import Path
import tempfile
import unittest

from run_suite import worker_options
from setup_suite import fixture_state


class FixtureSelectionTests(unittest.TestCase):
    def test_existing_adapter_cache_is_preserved_and_workers_use_the_new_one(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            legacy = root / "state"
            relative = Path("home/interfaces/cpp/rpp_plugin_types/replacement_benchmarks/"
                            "Regulator_Adapter_Client.hpp")
            self.assertEqual(fixture_state("replacement", root), legacy)
            (legacy / relative).parent.mkdir(parents=True)
            (legacy / relative).write_text("request.send().wait(io.waitScope)")
            (legacy / "state.json").write_text("{}")

            selected = fixture_state("replacement", root)
            self.assertNotEqual(selected, legacy)
            (selected / relative).parent.mkdir(parents=True)
            (selected / relative).write_text("rpp::wait_for_rpc_response(request.send(), io.waitScope)")
            (selected / "state.json").write_text("{}")
            for phase in ("quick", "nominal", "faults"):
                options = worker_options("replacement", root, phase)
                self.assertEqual(options[options.index("--state") + 1], selected)
            self.assertEqual((legacy / relative).read_text(), "request.send().wait(io.waitScope)")
            self.assertEqual(fixture_state("costmap_buffers", root), legacy)

    def test_current_adapter_in_default_location_is_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / "state"
            header = (state / "home/interfaces/cpp/rpp_plugin_types/communication_benchmarks"
                      / "Endpoint_Adapter_Client.hpp")
            header.parent.mkdir(parents=True)
            header.write_text("rpp::wait_for_rpc_response(request.send(), io.waitScope)")
            (state / "state.json").write_text("{}")
            self.assertEqual(fixture_state("communication", root), root / "state-rpc-v4")
            header.write_text("rpp::wait_for_rpc_response rpp::try_write_rpc_struct")
            self.assertNotEqual(fixture_state("communication", root), state)
            header.with_name("Endpoint_Adapter_Server.hpp").write_text("rpp::try_write_rpc_struct")
            self.assertNotEqual(fixture_state("communication", root), state)
            adapter = (state / "home/interfaces/python/rpp_plugin_types/communication_benchmarks"
                       / "Endpoint_AdapterClient.py")
            adapter.parent.mkdir(parents=True)
            adapter.write_text("executor.owns_current_loop()")
            self.assertEqual(fixture_state("communication", root), state)
