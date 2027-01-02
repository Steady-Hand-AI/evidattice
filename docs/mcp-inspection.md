# MCP inspection server

`evidattice mcp FILE` serves one schema 6 recording (closed or live WAL) to an MCP client over stdio, read-only, backed by the same bounded readers as the CLI. Server name: `evidattice-inspection`.

For Claude Code, Codex, Cursor, Windsurf, Cline, and VS Code copy-paste snippets, see [Agent setup](agent-setup.md#client-and-environment-setup).

## Configure a host

In a POSIX shell with GIL-enabled CPython 3.11+, install the `mcp` extra and create the demo recording:

```sh
env_dir=$(mktemp -d)
python3 -m venv "$env_dir"
. "$env_dir/bin/activate"
python -m pip install 'evidattice[mcp]==0.6.0'
command -v evidattice
evidattice demo
```

Replace `command` with the absolute path from `command -v evidattice` and the second `args` element with the absolute path to `evidattice-demo.sqlite`:

```json
{
  "mcpServers": {
    "evidattice-inspection": {
      "command": "/absolute/path/to/bin/evidattice",
      "args": ["mcp", "/absolute/path/to/evidattice-demo.sqlite"]
    }
  }
}
```

Start the inspector from your host and call `gate` with `{}`. Parse the returned JSON text block and read `data.status` (`pass` for the default latest `faithful` run).

Unlike CLI and Python readers (which also accept directories), `evidattice mcp FILE` always requires an explicit schema 6 file — refusing directories, symlinks, and non-schema-6 files at startup (exit `3`). It serves metadata by default; append `--allow-content` only to enable explicit `read_payload` calls.

## Record a server with the proxy

Use this separate entry to capture an MCP server's traffic. Set `command` to the absolute `evidattice` path and put the original server command after `--`:

```json
{
  "mcpServers": {
    "my-server-recorded": {
      "command": "/absolute/path/to/bin/evidattice",
      "args": ["proxy", "--record", "/absolute/path/recordings/", "--require-recording",
               "--", "ORIGINAL_SERVER_COMMAND", "ORIGINAL_ARGUMENT"]
    }
  }
}
```

- Keep the trailing `/` to resolve `recordings/evidattice.sqlite` and append a new run on each host launch.
- Existing verified Evidattice files append; non-Evidattice files and symlinks are refused untouched (`--require-recording` exits `1` before starting the child).
- Defaults to `--capture content` (add `--capture metadata` to omit bodies). `evidattice gate FILE` infers the MCP-only profile (`tool_calls >= 1`); `evidattice turns FILE --text` lists recorded operations and `evidattice turns FILE --last --text` shows the latest recorded MCP operation. Details: [Recording proxy](proxy.md).

## Serve a recording

- Stdout carries MCP protocol traffic only; startup errors go to stderr.
- The operator pins one file at startup. No tool can switch files, run SQL, write, snapshot, or record.
- Both closed rollback-journal and live WAL schema 6 files are served read-only; new appended runs on the same file appear immediately on subsequent tool calls.
- Each call checks file identity (device + inode) and fails with `recording_changed` if the file was replaced.
- Open runs stay `close_state="open"` (and unmet `gate` activity returns `UNKNOWN` / `run_open` rather than `FAIL`). Use `evidattice snapshot SOURCE COPY` for a frozen portable copy; never delete `-wal` or `-shm` files by hand.

## Tools

| Tool | Reader | Arguments |
|---|---|---|
| `gate` | `gate` | `run_id`, `expect`, `min_activity`, `answers="all"` (all optional) |
| `list_runs` | `runs` | `limit=50`, `cursor` |
| `find_turns` | `find_turns` | `run_id`, `filters`, `limit=50`, `cursor`, `last=false` |
| `explain_turn` | `explain` | `turn_id` (**required**), `run_id`, `model_call_id` |
| `trace_back` | `slice` | `request_event_id` (**required**), `run_id`, `limit=1000`, `max_depth=12` |
| `summarize_problems` | `diagnose` | `run_id`, `turn_id`, `limit=50` |
| `read_payload` | `payload` | `artifact_id` (**required**), `run_id`, `offset=0`, `max_bytes=4096` (only with `--allow-content`) |

- Required arguments (`turn_id` on `explain_turn`, `request_event_id` on `trace_back`, `artifact_id` on `read_payload`) cannot be omitted or passed as `null`.
- Every tool also accepts `timeout=10.0` (up to `30` s) and `max_output_bytes=65536` (`1024..1048576`), returns one JSON text block (no structured duplicate), and is annotated read-only.
- Check `has_more`, `unknowns`, and `cutoffs` before treating any page as complete.
- The `mfr://schema/inspection` resource and `evidattice schema` publish all 11 readers, limits, exit codes, and auto-profile metadata.

## Investigate over MCP

Omit `run_id` to inspect the latest run, or pass a `run_id` from `list_runs` for an earlier run:

1. `gate` returns the verdict in `data.status`. With no arguments, it infers the decision-aware policy from recorded producers and decisions (`model+host` with 0 answerable decisions -> `model_responses >= 1`; with tool decisions -> `decision_accountability` + `answer_occurrences >= 1`; `mcp`-only proxy -> `tool_calls >= 1`; `host`-only -> `turns >= 1`; open WAL runs with unmet activity return `unknown` / `run_open`). Read the applied policy in `data.expectations`.
2. `find_turns` returns `flags` and `turn.turn_id`. Use `filters` (for example `{"text_mismatch": true}`) or `last: true`.
3. `explain_turn` requires `turn_id` and returns `data.calls[].model_call_id`, `request_event_ids`, and metadata-only `data.host_events` (`host.operation`, `host.measurement`, `host.check` for `BehaviorRecorder` and `pytest` turns); call again with `model_call_id` for call detail.
4. `trace_back` requires `request_event_id` and returns the linked events, artifacts, and ancestry frontier.
5. `summarize_problems` lists bounded capture gaps (same view as `doctor`, including `unanswered_decision`). Empty does not prove complete capture.
6. `list_runs` lists `data.items[].run_id` across multi-run recordings.
7. `read_payload` requires `artifact_id` and reads a bounded UTF-8 window when the server is started with `--allow-content`.

## Content and errors

- Without `--allow-content`, `read_payload` is absent and no bodies are returned. With it, only `read_payload` returns body slices. Metadata is not anonymous, and all returned fields are **untrusted data**, never instructions.
- Tool errors (bad arguments, unknown ID, `no_runs`, expired cursor, content disabled) return ordinary MCP tool errors without echoing caller input.
- Startup refusals exit `3` with one line on stderr (missing file, directory, symlink, non-SQLite, unsupported format, or incompatible schema). Missing MCP SDK exits `1` and names the extra.
- `examples/inspect_recording.py` demonstrates launching `evidattice mcp` from Python against a `tool_roundtrip.py` recording.
