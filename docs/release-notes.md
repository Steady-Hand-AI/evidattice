# Evidattice 0.5.28

Install with `python -m pip install evidattice==0.5.28`.

- **Choose the right recording.** The README and CLI help link to read-only SQLite queries for [pytest](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/agent-guide.md#record-a-test-with-pytest) and [Python](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/agent-guide.md#record-typed-behavior-facts). For automation, give `gate` an explicit schema 6 file. A directory can select an older host recording even when a newer pytest run failed.
- **Finish queued work.** Call the worker returned by `q.worker(handler)` once per item before waiting for the queue to drain.
- **Submit the tool answer.** The [MCP host example](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/easy-integration.md#model-calls-and-mcp-tools) now shows the second model request. Declare complete model coverage only if every call, including retries, was captured. [Proxy guidance](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/proxy.md) explains file reuse.
- **Read inspection errors.** Invalid `--max-output-bytes` values now produce a readable message in text mode. This error takes precedence over an empty directory and exits 1. For automation use [`doctor FILE --json`](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/inspection.md#cli).

Recording formats, JSON error handling, MCP tools and gate defaults are unchanged.
