"""One source of truth for script preparation and execution plans."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    suite: str
    name: str
    batch_size: int
    # A script invokes its roots in this order. Only one root can have children.
    roots: tuple[str, ...] = ()
    # Entry i names the parent of node i+1, with the composite root numbered 0.
    parents: tuple[int, ...] = ()
    language: str = "cpp"

    @property
    def stages(self):
        return max(1, len(self.roots)) + len(self.parents)

    @property
    def depth(self):
        levels = [1]
        for parent in self.parents:
            levels.append(levels[parent] + 1)
        return max(levels)

    @property
    def fanout(self):
        return max((self.parents.count(parent) for parent in set(self.parents)), default=0)

    @property
    def rpc_calls(self):
        return sum(root != "python" for root in self.roots) if self.language == "python" else 0


def tree(size, depth, fanout):
    """Keep a spine of the chosen depth and fill the remaining child slots."""
    parents = list(range(depth - 1))
    levels = list(range(1, depth + 1))
    # Iteration includes newly appended nodes. No edge extends beyond the spine.
    for index, level in enumerate(levels):
        if level == depth:
            continue
        available = fanout - parents.count(index)
        count = min(available, size - len(levels))
        parents.extend([index] * count)
        levels.extend([level + 1] * count)
        if len(levels) == size:
            break
    if len(levels) != size:
        raise ValueError(f"Cannot fit {size} components in depth {depth}, fanout {fanout}")
    return tuple(parents)


def hierarchy_cases():
    # Keep nested UUID folders well below Linux's path length limit.
    yield Case("hierarchy", "single_1", 32768, ("group",))
    for size in (5, 10, 50, 100):
        batch = 32768 // size
        yield Case("hierarchy", f"flat_{size}", batch, ("group",) * size)
        depth = size.bit_length()
        for shape, levels, width in (
            ("wide", 2, size - 1),
            ("binary", depth, 2),
            ("branched", depth, min(4, size - depth + 1)),
            ("deep", min(size - 1, 20), 2),
        ):
            yield Case("hierarchy", f"{shape}_{size}", batch, ("group",),
                       tree(size, levels, width))


def cases():
    for name in ("plain", "virtual", "pluginlib"):
        yield Case("native", name, 65536)
    for name in ("rpp_direct", "rpp_guarded_single", "rpp_guarded_concurrent"):
        yield Case("native", name, 65536, ("cpp",))
    yield Case("native", "ros_intra", 128)
    yield from hierarchy_cases()

    # Each invocation performs five identical transforms. The flat and grouped
    # Python cases also hold the Python/C++ work split fixed at two/three.
    yield Case("language", "cpp_flat", 8192, ("cpp",) * 5)
    yield Case("language", "cpp_grouped", 8192, ("cpp", "group", "cpp"), (0, 0))
    yield Case("language", "python_native", 512, ("python",) * 5, language="python")
    yield Case("language", "python_alternating", 8,
               ("python", "cpp", "python", "cpp", "python"), language="python")
    yield Case("language", "python_flat", 8,
               ("python", "cpp", "cpp", "cpp", "python"), language="python")
    yield Case("language", "python_grouped", 8,
               ("python", "group", "python"), (0, 0), language="python")


CASES = {case.name: case for case in cases()}
