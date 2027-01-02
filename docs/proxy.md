# Recording proxy

Record one stdio MCP server without changing host code. Replace `SERVER_COMMAND ARGUMENT...` with:

```text
evidattice proxy --record /absolute/path/to/recordings/ -- SERVER_COMMAND ARGUMENT...
```

- One client, one child server. Both byte streams forward unchanged; a separate bounded observer records what it can.
- Pass the child as an argument vector after `--` (not a shell string). It inherits working directory and environment.
- Stdout carries MCP protocol bytes only. Parent stdio stays blocking, and proxy diagnostics print to stderr with the `evidattice proxy:` prefix alongside child stderr.
- Needs POSIX pipes and only the standard-library core (no MCP SDK required). For copy-paste client configs, see [Agent setup](agent-setup.md#client-and-environment-setup) and [MCP inspection](mcp-inspection.md#record-a-server-with-the-proxy).

## Options

| Option | Effect |
|---|---|
| `--record DIR/` | Existing directory or trailing-`/` path resolves to `<dir>/evidattice.sqlite` and appends a new run per launch (creating a missing leaf directory if its parent exists). |
| `--record FILE` | Creates a new schema 6 recording or appends to an existing verified one. Non-Evidattice files, symlinks, and orphan sidecars are preserved untouched and report `recording_unavailable` on stderr. |
| no `--record` | Forward only. |
| `--capture content` | Default. Retains tool arguments and results. |
| `--capture metadata` | Omits bodies (names and IDs can still be sensitive). |
| `--require-recording` | Requires `--record`. Waits for recorder initialization; exits `1` without starting the child if the destination is refused. |

Without `--require-recording`, an unavailable destination forwards traffic without capture. A successful start prints the recording path on stderr after initialization.

## What is recorded

- Client `tools/list` and `tools/call` requests and their matching responses become operations at the `mcp` boundary; other JSON-RPC traffic forwards unrecorded.
- Proxy recordings have no host turns, model calls, decisions, or dispatches (`unattributed_operation` is expected).
- Successful results, tool `isError` results, and JSON-RPC errors stay distinct; a non-`"complete"` `resultType` is recorded as partial.
- The proxy never retries, reconnects, restarts the child, or merges equal calls.

## Inspect

```sh
evidattice gate FILE --text            # infers MCP-only profile (tool_calls >= 1)
evidattice check FILE --expect mcp     # MCP boundary and integrity check
evidattice turns FILE --text           # lists operations when there are no turns
evidattice turns FILE --last --text    # shows the latest recorded MCP operation
evidattice doctor FILE                 # lists unattributed_operation with name and status
evidattice sql FILE "SELECT o.operation_id, o.name, o.status, e.payload_ref FROM operations AS o LEFT JOIN events AS e ON e.run_id=o.run_id AND e.event_id=o.end_event_id WHERE o.run_id=? AND o.method='tools/call'" --params '["RUN_ID"]' --limit 20
evidattice payload FILE ARTIFACT_ID --run RUN_ID --max-bytes 128
```

`evidattice gate FILE` infers the MCP-only profile (`expect=["mcp"]`, `min_activity={"tool_calls": 1}`) automatically; pass `--expect model,host,mcp` to require host and model coverage too. `evidattice doctor FILE` reports operation `name` and `status` in `location` on `unattributed_operation` items. `evidattice mcp FILE` reads proxy recordings live (including WAL) or closed. Try `examples/proxy_server.py` (`answer({})` returns `42`).

## Limits

Observer limits only (larger wire frames still pass through):

| Limit | Value |
|---|---|
| Copied bytes per frame | 64 KiB |
| JSON depth / projected nodes | 32 / 4,096 |
| ID and key length | 256 bytes |
| In-flight requests | 128 |
| Observer queue | 32 chunks of 16 KiB |
| Forwarding buffer | 64 KiB per direction |

When loss makes request identity uncertain, correlation stops for that connection while forwarding continues; duplicate live IDs mark only that ID ambiguous.

## Shutdown and troubleshooting

After EOF, interrupt, or child exit, the proxy waits up to 2 s for the child, then terminates (0.5 s), then kills (0.5 s); observer cleanup takes up to 1.5 s. Once started, the proxy returns the child's exit status (`128 + signal` on signal death).

| Symptom | Meaning and action |
|---|---|
| `recording_unavailable` at startup | `--require-recording` exits `1`; optional capture forwards without recording. Use a directory, a fresh file, or an existing verified schema 6 file without orphan sidecars. |
| Writer or capacity failure after startup | Forwarding continues; lost observations cannot be recovered. |
| Observer limit or ambiguous correlation on stderr | Evidence is incomplete from that point forward. |
| Recording not portable | Keep sidecar files and run `evidattice snapshot SOURCE COPY` (optional `--overwrite`). |
| No turns or `--expect model,host,mcp` fails | Expected for MCP-only proxy capture. Use [Easy integration](easy-integration.md) to record host and model boundaries too. |
