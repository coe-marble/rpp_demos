# RPP execution benchmarks

Run `./run_all.sh` here for setup and A–C in order.
Use `./run_all.sh --quick-only` for the quick check.
Use `./setup.sh` for preparation alone, or `./run_all.sh --from B` to
restart with hierarchy. See the [common launcher
guide](../README.md) for options and output numbering.

The `native`, `hierarchy` and `language` suites share a scalar workload.
Preview their cases from this directory without preparing or running workers.

```bash
python3 run.py --plan --output /tmp/rpp-execution-preview --repeats 1
```

Use the execution runbook for isolated setup, measurements and interpretation.

- [Integration checkout](../../../../rpp_docs/docs/benchmarks/execution.md)
- [GitHub](https://github.com/coe-marble/rpp_docs/blob/develop/docs/benchmarks/execution.md)
