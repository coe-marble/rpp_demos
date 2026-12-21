# RPP and ROS communication benchmarks

Run `./run_all.sh` here for setup and D1–D6.
Use `./run_all.sh --quick-only` for the quick check.
Use `./setup.sh` to prepare the suite separately. The launcher defaults to
`$HOME/.cache/rpp-communication-v2`. Use `--dry-run` to preview the sequence
or `--help` for cooldown and experiment selection options. See the
[common launcher guide](../README.md) for output numbering.

For a separate TCP comparison, use `./run_all.sh --tcp-fairness --repeats 1`.
This needs Linux send and receive limits of at least 4 MiB. The launcher
checks the limits before setup and leaves them unchanged. See the
[TCP comparison guide](../../../../rpp_docs/docs/benchmarks/communication.md#verify-tcp-socket-buffers)
for host settings, the full experiment and how to interpret the results.

Documentation is maintained in `rpp_docs`:

- [Read the guide in the integration checkout](../../../../rpp_docs/docs/benchmarks/communication.md).
- [Read the guide on GitHub](https://github.com/coe-marble/rpp_docs/blob/develop/docs/benchmarks/communication.md).
