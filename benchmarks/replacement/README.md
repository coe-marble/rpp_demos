# Runtime replacement in simulation

Run `./run_all.sh` here for setup, nominal cases and faults.
Use `./run_all.sh --quick-only` for the quick check.
Use `./setup.sh` for preparation alone, or `./run_all.sh --through nominal`
to omit fault injection. See the [common launcher guide](../README.md) for
options and output numbering.

A C++ script drives two periodic RPP slots. One undergoes a lifecycle change
while the other continues executing. The controller fixture uses identical PI
arithmetic in native C++ and a Python component server.

Preview a small matrix from this directory. Planning only prints JSON.

```bash
python3 run.py --plan --output /tmp/replacement-preview \
  --case reference active stateful_cold stateful_warm in_flight \
  --load-percent 0 50 --repeats 1 --cycles 3
```

See the [integration runbook](../../../../rpp_docs/docs/benchmarks/replacement.md)
or [GitHub guide](https://github.com/coe-marble/rpp_docs/blob/develop/docs/benchmarks/replacement.md)
for isolated preparation, builds, fault injection, metric definitions and limitations.
The `external_loss` case deliberately exits its own Python component host.
The worker records the failed RPC and attempts deactivation. If deactivation
fails, it tries to unload the source before activating the prepared fallback.
RPP can release a failed remote component once it has drained local calls
and confirmed the child process exited. A disconnected socket alone is
insufficient. The fallback uses the last integral captured before the fault.
Unrecovered service and shutdown failures are preserved and produce a nonzero exit.
