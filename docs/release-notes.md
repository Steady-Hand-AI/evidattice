# Evidattice 0.5.26

This local candidate collects evidence for evaluating Python application behavior. Start with the [agent guide](agent-guide.md) from this revision. It installs the checkout with `python -m pip install .` in a fresh environment and runs a complete example without credentials or an SDK.

## Collect and read scenario evidence

Opt in with `evidattice.behavior.BehaviorRecorder`. A schema 7 SQLite recording stores scenario events and typed measurements with their sources, coverage and reasons for missing values.

- Use `-p evidattice.pytest_scope --evidattice-recording=PATH` with pytest 9.2 to attribute observations to individual test attempts. Markers can supply a scenario, version and approved parameter labels. Incomplete mappings stay local. The plugin preserves native test outcomes.
- Supply local clients explicitly to `evidattice.adapters.Adapters`. Observe HTTP attempts, SQLite or PostgreSQL transactions, and operations on a worker queue you own. A simulated sink can report receipts and committed effects separately. A successful request alone cannot establish that an effect occurred.
- Use a bounded `StateQuery` with a separate read-only connection to observe committed rows in SQLite (WAL) or PostgreSQL (synchronous psycopg). Close the recorder, copy its file and open the copy read-only. Match each measurement to the coverage for its execution, source and completion event.

In the walkthrough, the function returns the number of rows it commits with capture both off and on. The query has a one-row limit. Each row below describes both runs for that input.

| Application return and committed rows | Coverage | Recorded count | Reason |
|---|---|---|---|
| 1 | complete | `1` | `NULL` |
| 2 | partial | `NULL` | `state_read_truncated` |

The second match shows that the limit was exceeded. The reader cannot establish the total, so the measurement is missing. A count of zero would require a complete read with no matches.

## Inspect MCP host recordings

`Recorder` continues to write schema 6. The CLI and the MCP inspection server use this profile. Legacy CLI readers refuse schema 7 with `incompatible_profile` (exit 3).

For schema 6, `evidattice gate FILE` and the MCP `gate` tool share the default policy `--expect model,host,mcp --min-answer-occurrences 1`. Only `gate` gives a verdict. CLI exits are 0 for PASS, 2 for FAIL and 4 for UNKNOWN. MCP tools can omit `run_id` for a single-run recording.

## Earlier versions

If you are moving from MCP Flight Recorder, follow the [0.5.25 migration note](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.25/README.md#migrate-from-mcp-flight-recorder) for imports, commands and logging. The sole installed command is `evidattice`.

Earlier changes remain in the [0.5.24 release notes](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.24/docs/release-notes.md) and [0.5.25 changelog](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.25/CHANGELOG.md).
