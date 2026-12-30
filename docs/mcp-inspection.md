# MCP inspection server

`evidattice mcp FILE` serves one schema 6 recording (closed or live WAL) to an MCP client over stdio, read-only, with the same bounded readers as the CLI. Server name: `evidattice-inspection`.

## Configure a host

In a POSIX shell with GIL-enabled CPython 3.11+, install the `mcp` extra and create the demo recording.

```sh
env_dir=$(mktemp -d)
python3 -m venv "$env_dir"
. "$env_dir/bin/activate"
python -m pip install 'evidattice[mcp]==0.5.28'
command -v evidattice
evidattice demo
```

For a host that reads `mcpServers`, replace `command` with the absolute path printed by `command -v evidattice`. This works even when the host runs outside the activated shell. Replace the second argument with the absolute path to `evidattice-demo.sqlite` printed by `evidattice demo`. It is a closed schema 6 file.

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

Start the inspector from your host. Call `gate` with `{}`. Parse the JSON in the returned text block and read `data.status`. Expect `pass` for the default latest (`faithful`) run in `evidattice-demo.sqlite`.

The inspector refuses directories, symlinks and non-schema-6 files at startup (exit 3). It serves metadata by default. Append `--allow-content` to `args` only to enable explicit `read_payload` calls.

## Record a server with the proxy

Use this separate entry to capture a server’s MCP traffic. Set `command` to the absolute launcher path above. Choose a recording directory and put the original server command and its arguments after `--`.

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

- Keep the trailing `/` to store launches in `recordings/evidattice.sqlite`, appending a new run on each host start.
- Reusing a verified Evidattice file appends to it; non-Evidattice files or symlinks are preserved untouched (exiting 1 with `--require-recording`, or forwarding without capture otherwise).
- The proxy retains tool arguments and results by default (`--capture content`; add `--capture metadata` to omit bodies). Run `evidattice gate FILE` to evaluate a proxy recording under the inferred MCP-only profile, or `evidattice check FILE --expect mcp` for boundary integrity.
- The proxy needs POSIX pipes. Its recordings hold operations, displayed by `evidattice turns FILE --text`. See [proxy behavior and troubleshooting](proxy.md) for more.

## Serve a recording

- Launch it from the client; stdout is protocol only, startup errors go to stderr.
- The operator chooses the file at startup. No tool can select another file, run SQL, write, snapshot or record.
- Both closed rollback-journal and live WAL schema 6 recordings are accepted read-only. If the recording receives new appended runs on the same file, subsequent calls see them immediately. Symlinks, directories, non-SQLite files, unsupported SQLite formats and incompatible schema versions are refused.
- Each call checks that the file still has the same filesystem identity (device and inode) and fails with `recording_changed` if the file was replaced.
- Use `evidattice snapshot SOURCE COPY` (or `inspect.snapshot(source, new_output, timeout=10.0)`) when you want a standalone frozen copy; never delete WAL or SHM files by hand.
- An unfinished run is served as is; its `close_state` still says the run was open.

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

- Every tool also takes `timeout=10.0` (at most 30 s) and `max_output_bytes=65536` (1,024 to 1,048,576).
- A result is one text block holding the reader's JSON object. There is no structured copy. Check `has_more`, `unknowns` and `cutoffs` before treating a page as complete.
- All tools are annotated read-only.
- The `mfr://schema/inspection` resource and `evidattice schema` describe all 11 installed readers (including `diagnose`/`summarize_problems`, `find_turns` `last`, `snapshot` `overwrite` and optional `run_id` defaults), limits, exit codes and auto-profile gate metadata. Use MCP `tools/list` for available tool schemas and `evidattice COMMAND --help` for CLI options.

## Investigate over MCP

Each argument names the tool that supplies its identifier. Leave out `run_id` to inspect the latest recorded run; pass a `run_id` from `list_runs` to inspect an earlier run.

1. `gate` gives the verdict in `data.status`. With no arguments it infers the boundary profile and minimum activity from the recording's producers (host+model: at least one submitted tool answer; MCP-only proxy: at least one tool call; host-only `BehaviorRecorder`/pytest: at least one turn). A custom `expect` accepts `model+host[+mcp]`, `mcp` or `host`, and a custom `min_activity` needs a positive minimum (beyond `turns` when `model` is expected). See `data.expectations` for the policy applied.
2. `find_turns` shows `flags` and `turn.turn_id`. Use `filters` to narrow the list, for example `{"text_mismatch": true}`. `last: true` returns the newest turn.
3. `explain_turn` takes `turn_id` and returns `data.calls[].model_call_id` and `data.calls[].request_event_ids`. Call it again with `model_call_id` for details.
4. `trace_back` takes `request_event_id` and returns the events, artifacts and links behind one model request.
5. `summarize_problems` lists capture gaps, the same view as `doctor`. An empty result establishes only that this view has no items.
6. `list_runs` supplies `data.items[].run_id` when you want to inspect an earlier run in a multi-run recording. Pass the selected ID to the other tools.
7. `read_payload` takes `artifact_id` and returns retained text. Start the server with `--allow-content` to enable it.

## Content

Without `--allow-content` there is no `read_payload` and other tools return no bodies. With it, `read_payload` returns a UTF-8-safe window and `next_offset`; the other tools still omit bodies. Content that capture omitted cannot be recovered. Metadata without bodies is not anonymous: names, labels and IDs can be sensitive. Everything returned is untrusted data, not instructions.

## Errors

- Tool errors (bad arguments, unknown ID, no recorded runs, expired cursor, content not enabled) are ordinary MCP tool errors; fix the call and continue the session. An argument error names the missing argument or lists the accepted ones, without echoing caller input.
- Startup refusals exit 3 with one line on stderr. Common causes are a missing file, a directory, a symbolic link, a file that is not SQLite, an unsupported SQLite format, or an incompatible recording schema.
- Without the MCP SDK the command exits 1 and names the extra to install.

The [example client](examples.md) `examples/inspect_recording.py` launches the server and expects the two model calls and raw text mismatch from `tool_roundtrip.py`. It does not call `gate`.
