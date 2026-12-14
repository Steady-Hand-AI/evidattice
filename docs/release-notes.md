# Evidattice 0.5.27

This patch makes it easier to collect and inspect evidence from an installed package. Recording formats, CLI flags, exit codes and MCP tools are unchanged.

Install with `python -m pip install evidattice==0.5.27`. Choose a starting point below.

- [pytest](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/agent-guide.md#record-a-test-with-pytest) shows how to record one ordinary test and find its call outcome in SQLite.
- [Python](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/agent-guide.md#record-typed-behavior-facts) records a decimal subtotal and a missing tax value without an SDK or pytest.
- [MCP](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/mcp-inspection.md#configure-a-host) launches the inspector separately from the proxy. Call `gate` with `{}` on the faithful demo recording.
- [CLI](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/inspection.md#cli) explains file selection, per-read timeouts and `doctor FILE --json`. All 14 subcommands now include examples and exit guidance.

The [0.5.26 release notes](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.26/docs/release-notes.md) cover the evidence collector and the limits of incomplete observations.
