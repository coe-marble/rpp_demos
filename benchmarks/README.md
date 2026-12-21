# RPP benchmarks

From this directory, `./run_all.sh` runs execution, communication, costmap
buffers and replacement in order. Each suite runs its own `setup.sh` and selected
experiments. Quick checks run only with `--quick-only`. Use `./setup.sh` to prepare all four without
starting any measurements.

```bash
./run_all.sh --dry-run
./run_all.sh --quick-only
./run_all.sh
```

Each directory has the same two entry points. For example, use
`./execution/run_all.sh` for A–C, or `./communication/run_all.sh --from D3`
to repeat D3 onward without a quick check. At the top level,
`./run_all.sh --from D2` runs D2–D6, costmap buffers and replacement in a
new results directory. See `--help` for selectors.
The replacement fault phase deliberately stops its own Python component host.

Communication benchmarks compare RPP RPC against ROS 2 over TCP loopback
and separately against Fast DDS shared memory (64 MiB). Each RPP workload
runs once per repetition. Eligible C++ RPC buffers are borrowed automatically.
D5 compares Python sync and async calls at 1 and 10 MiB. It also compares
native request copying and borrowing by default. Use `--no-native-python`
to skip both native modes.

After updating the RPC disconnect handling, rebuild the RPP C++ overlay and
use the matching plugin registrator before running the benchmarks. Setup
preserves old generated clients in `state` and prepares new ones in
`state-rpc-v4` for communication or `state-rpc-v2` for other suites when needed. The launcher passes the selected directory to
each worker. Previous measurement folders are unchanged.

The master saves results under `~/.cache/rpp-benchmarks/results`. Subsequent
launches reserve `results (2)`, `results (3)` and so on. Use `--output DIR`
to choose a different base name. A standalone suite uses its own cache.
The default is ten repetitions, 60 seconds between phases and 15 seconds
between repetition blocks. Set either cooldown to zero to disable it.

Failed measurements stay in the phase's `failures.json`. The launcher continues
with independent phases and suites, then lists failed steps in
`sequence_failures.json` and exits with status 1 if any remain. Failed setup
skips the affected suite. Ctrl+C still stops the sequence immediately.
Communication retries a watchdog timeout before measurement up to three
times. Use `--startup-retries 0` to disable this. See `retries.json` in the
affected phase for each attempt.

## Setup and measurement guides

- [Read the guide in the integration checkout](../../../rpp_docs/docs/benchmarks/README.md).
- [Read the guide on GitHub](https://github.com/coe-marble/rpp_docs/blob/develop/docs/benchmarks/README.md).

The [execution suite](execution/) measures native dispatch and guarded access,
component hierarchy scaling, and mixed Python/C++ pipelines. Its
[runbook](../../../rpp_docs/docs/benchmarks/execution.md) covers isolated
preparation, builds and interpreting paired results.

The [replacement suite](replacement/) measures interruption, state transfer,
guarded calls and recovery during repeated replacements in simulation. Its
[runbook](../../../rpp_docs/docs/benchmarks/replacement.md) describes the
fault cases and how to interpret gaps and incomplete recovery.

The [communication suite](communication/) compares RPP calls with ROS 2
services and reliable topic echoes. A separate one-way workload measures
ROS stream delivery. The [runbook](../../../rpp_docs/docs/benchmarks/communication.md)
covers buffer policies, independent size and rate sweeps, and archived results.

The [costmap buffer benchmark](costmap_buffers/) compares copying a received
Nav2 grid into Cap’n Proto with borrowing the ROS cell buffer. See the
[runbook](../../../rpp_docs/docs/benchmarks/costmap-buffers.md) for build and run commands.
