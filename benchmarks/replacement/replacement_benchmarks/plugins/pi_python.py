"""Remote PI implementation for the C++ replacement worker."""

from __future__ import annotations

import os
from pathlib import Path

from rpp_plugin_types.replacement_benchmarks import Regulator
from rpp_py.capnp_schema import get_struct_class
from rpp_py.lifecycle import CallbackResult
from rpp_schema.replacement_benchmarks import IntegralState


class PiPython(Regulator):
    def on_configure(self, context) -> CallbackResult:
        # Prime the adapter's process-local schema cache before timed handover.
        get_struct_class("replacement_benchmarks", "IntegralState")
        return CallbackResult()

    def on_activate(self, state: IntegralState | None = None) -> CallbackResult:
        self.integral = state.integral if state is not None else 0.0
        return CallbackResult()

    def on_deactivate(self) -> CallbackResult:
        return CallbackResult()

    def step(self, error: float) -> float:
        # Only the isolated fault trial sends this input and provides a marker.
        # Exit our own host mid-RPC, without a successful reply or cleanup.
        if error == -1.0 and "RPP_REPLACEMENT_EXIT_MARKER" in os.environ:
            marker = Path(os.environ["RPP_REPLACEMENT_EXIT_MARKER"])
            with marker.open("x") as stream:
                stream.write(str(os.getpid()))
            os._exit(73)
        self.integral += 0.125 * error
        return 0.5 * error + self.integral

    def getIntegral(self) -> float:
        return self.integral
