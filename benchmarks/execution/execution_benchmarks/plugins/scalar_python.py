from rpp_plugin_types.execution_benchmarks import Stage


class ScalarPython(Stage):
    def step(self, value: int) -> int:
        return (value * 6364136223846793005 + 1442695040888963407) & 0xFFFFFFFFFFFFFFFF
