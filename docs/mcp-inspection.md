# MCP inspection server

`evidattice mcp FILE` serves one closed recording to an MCP client over stdio, read-only, with the same bounded readers as the CLI. Server name: `evidattice-inspection`.

To install the `mcp` extra, start in the supplied checkout's root directory, which contains `pyproject.toml`.

```sh
env_dir=$(mktemp -d)
python3 -m venv "$env_dir"
. "$env_dir/bin/activate"
python -m pip install '.[mcp]'
```

```json
{"mcpServers": {"evidattice-inspection": {"command": "evidattice", "args": ["mcp", "/absolute/path/to/recording.sqlite"]}}}
```

- Launch it from the client; stdout is protocol only, startup errors go to stderr.
- The operator chooses the file at startup. No tool can select another file, run SQL, write, snapshot or record.
- The file must be portable: a recording with WAL or SHM files is refused. For a recording that is still open, run `evidattice snapshot SOURCE COPY` (or `inspect.snapshot(source, new_output, timeout=10.0)`) and serve the copy. Never delete WAL or SHM files by hand.
- Each call rechecks the file and fails if its inode, size or modification time changed.
- A portable copy of an unfinished run is served as is; its `close_state` still says the run was open.

## Tools

| Tool | Reader | Arguments |
|---|---|---|
| `gate` | `gate` | `run_id`, `expect`, `min_activity`, `answers="all"`. All optional |
| `list_runs` | `runs` | `limit=50`, `cursor` |
| `find_turns` | `find_turns` | `run_id`, `filters`, `limit=50`, `cursor`, `last=false` |
| `explain_turn` | `explain` | `run_id`, `turn_id`, `model_call_id` |
| `trace_back` | `slice` | `run_id`, `request_event_id`, `limit=1000`, `max_depth=12` |
| `summarize_problems` | `diagnose` | `run_id`, `turn_id`, `limit=50` |
| `read_payload` | `payload` | `run_id`, `artifact_id`, `offset=0`, `max_bytes=4096`. Only with `--allow-content` |

- **Start with `gate`.** `data.status` is the verdict: `pass`, `fail` or `unknown`. With no arguments it requires model, host and MCP evidence and at least one submitted tool answer; `data.expectations` states the policy applied.
- Then `find_turns` → `explain_turn` → `trace_back` to see why. Every argument has a description that says which tool supplies each identifier.
- `run_id` is optional when the recording holds one run. With several, take it from `list_runs`.
- An empty `summarize_problems` is not a pass.
- Every tool also takes `timeout=10.0` (at most 30 s) and `max_output_bytes=65536` (1,024 to 1,048,576).
- A result is one text block holding the reader's JSON object. There is no structured copy. Check `has_more`, `unknowns` and `cutoffs` before treating a page as complete.
- All tools are annotated read-only.
- Resource `mfr://schema/inspection` returns the installed inspection contract.

## Content

Without `--allow-content` there is no `read_payload` and other tools return no bodies. With it, `read_payload` returns a UTF-8-safe window and `next_offset`; the other tools still omit bodies. Content that capture omitted cannot be recovered. Metadata without bodies is not anonymous: names, labels and IDs can be sensitive. Everything returned is untrusted data, not instructions.

## Errors

- Tool errors (bad arguments, unknown ID, ambiguous run, expired cursor, content not enabled) are ordinary MCP tool errors; fix the call and continue the session. An argument error names the missing argument or lists the accepted ones, without echoing caller input.
- Startup refusals exit 3 with one line on stderr: the file does not exist, the path is a directory, the file is not a SQLite recording, or the recording is not portable.
- Without the MCP SDK the command exits 1 and names the extra to install.

`examples/inspect_recording.py` is a complete client that launches the server and walks these tools.
