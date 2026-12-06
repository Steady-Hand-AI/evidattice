# Recording proxy

Record one stdio MCP server without changing host code. Replace the server's launch command `SERVER_COMMAND ARGUMENT...` with:

```text
evidattice proxy --record /absolute/path/to/recordings/ -- SERVER_COMMAND ARGUMENT...
```

- One client, one child server. Both byte streams are forwarded unchanged; a separate bounded observer records what it can.
- Give the child as an argument vector after `--`, not as a shell string. It inherits the working directory and environment.
- Stdout carries protocol bytes only. Proxy diagnostics and the child's stderr go to stderr.
- Needs POSIX pipes. Windows is not tested.
- Uses the standard-library core; the MCP SDK is not required.

## Options

| Option | Effect |
|---|---|
| `--record DIR/` | An existing directory, or a path ending in `/`, gets a new `.sqlite` file per launch. A missing last directory is created if its parent exists. |
| `--record FILE` | Must not exist. Only the first launch records; later launches forward and report `recording_unavailable` on stderr. |
| no `--record` | Forward only. |
| `--capture metadata` | Default. Bodies are omitted. Names and IDs can still be sensitive. |
| `--capture content` | Retains tool arguments and results. |
| `--require-recording` | Wait for the recorder to initialize and refuse to start the child if it cannot. Needs `--record`. Later capture loss is still only reported. |

The recording path is printed on stderr after the recorder has initialized. Existing files are never overwritten.

## What is recorded

- Client `tools/list` and `tools/call` requests with their matching responses become operations at the `mcp` boundary. Everything else (initialization, notifications, progress, cancellation, unknown methods) is forwarded and not recorded.
- No host turns, model calls, decisions or dispatches exist in a proxy recording. `unattributed_operation` is expected.
- A successful result, a tool `isError` result and a JSON-RPC error stay distinct. A response whose `resultType` is present and not `"complete"` is recorded as partial.
- The proxy does not retry, reconnect, restart the child or merge calls with equal arguments.

## Inspect

```sh
evidattice check FILE --expect mcp     # boundary evidence; a proxy recording cannot pass gate
evidattice turns FILE --text           # lists the operations when there are no turns
evidattice doctor FILE
evidattice sql FILE "SELECT o.operation_id, o.name, o.status, e.payload_ref FROM operations AS o LEFT JOIN events AS e ON e.run_id=o.run_id AND e.event_id=o.end_event_id WHERE o.run_id=? AND o.method='tools/call'" --params '["RUN_ID"]' --limit 20
evidattice payload FILE ARTIFACT_ID --run RUN_ID --max-bytes 128
```

`payload` returns text only for `--capture content` recordings. `check --expect mcp` checks the evidence that was captured, not that every frame was captured: keep the proxy's stderr, because observer loss can happen before the recorder sees anything. The [MCP inspection server](mcp-inspection.md) reads proxy recordings too.

`examples/proxy_server.py` is a deterministic server (`answer({})` returns `42`) to try this with.

## Limits

Observer limits, not wire limits; larger frames still pass through.

| Limit | Value |
|---|---|
| Copied bytes per frame | 64 KiB |
| JSON depth / projected nodes | 32 / 4,096 |
| ID and key length | 256 bytes |
| In-flight requests | 128 |
| Observer queue | 32 chunks of 16 KiB |
| Forwarding buffer | 64 KiB per direction |

When a loss makes request identity uncertain, correlation stops for the rest of the connection and forwarding continues. A duplicate live ID makes only that ID ambiguous.

## Shutdown and exit status

After EOF, interruption or child exit, the proxy waits up to 2 s for the child, then terminates it (0.5 s), then kills it (0.5 s). Observer cleanup takes up to 1.5 s. The child's exit status is returned; death by signal maps to `128 + signal`.

## Troubleshooting

| Symptom | Meaning and action |
|---|---|
| `recording_unavailable`, path exists, writer or capacity failure | Forwarding continued without capture. Use a directory destination or a new path; lost observations cannot be recovered. |
| Observer limit or ambiguous correlation on stderr | Evidence is incomplete from that point. Nothing is retried or invented. |
| Broken pipe or child failure | A transport problem; the proxy does not repair it. Read the child's status and stderr. |
| Recording not portable | Keep the files; run `evidattice snapshot SOURCE COPY`. |
| No turns, no model explanation, gate fails | Expected for MCP-only capture. Use [Easy integration](easy-integration.md) to record the host too. |
