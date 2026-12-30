# Evidattice

Evidattice records what Python applications, tests and MCP hosts do. It stores the evidence in portable SQLite files.

Use a POSIX shell, GIL-enabled CPython 3.11+ and SQLite 3.35+ with JSON1, foreign keys and WAL on a local filesystem. Start in an empty directory.

```sh
env_dir=$(mktemp -d)
python3 -m venv "$env_dir"
. "$env_dir/bin/activate"
python -m pip install evidattice==0.5.28
```

The core and CLI use only the standard library. Each example works without a checkout.

**Recorded with pytest or `BehaviorRecorder`?** All recorders write the same schema 6 SQLite format. The first two guides show how to query closed recordings with a read-only SQLite connection, or inspect them with the CLI and MCP server.

| Task | What to look for |
|---|---|
| [Record a test with pytest](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/agent-guide.md#record-a-test-with-pytest) | Query the run ID, turn ID and native call outcome. |
| [Record a Python function](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/agent-guide.md#record-typed-behavior-facts) | Query a decimal subtotal and missing tax with the base install. |
| [Inspect a recording over MCP](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/mcp-inspection.md#configure-a-host) | Install the MCP extra and ask the inspector for the verdict on a closed demo file. |
| [Inspect a recording with the CLI](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/inspection.md#cli) | Run the demo, check a verdict and get diagnostics as JSON. |

Core `Recorder`, `AgentRecorder`, `BehaviorRecorder`, the pytest plugin and `evidattice proxy` all write canonical schema 6 SQLite recordings. [Changes in 0.5.28](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/CHANGELOG.md#0528)

## Try the schema 6 demo

```sh
evidattice demo
```

The demo needs no credentials, SDK or network. It writes four `demo_case` runs into `evidattice-demo.sqlite` and prints `--run` commands to inspect them.

| `demo_case` | `gate` verdict | Exit |
|---|---|---|
| `faithful` | PASS: the evidence is consistent | 0 |
| `mutated` | FAIL: the submitted answer differs from its recorded source | 2 |
| `incomplete` | UNKNOWN: required evidence is missing | 4 |
| `mixed` | UNKNOWN by default; PASS with `--answers mcp`, which excludes the validated local answer | 4 / 0 |

Exit 1 means a bad request. Exit 3 means the recording could not be read.

## Record from your host

Start with this setup to check where recordings go. Directory paths append runs into `evidattice.sqlite`. The context manager closes it on exit.

```python
from evidattice.easy import AgentRecorder

with AgentRecorder("recordings/", strict=True) as rec:
    print(rec.path)
```

Use `strict=True` during integration so wiring mistakes raise. It does not guarantee complete capture. `AgentRecorder()` defaults to `path="evidattice.sqlite"`, `capture="content"` (pass `capture="metadata"` or a `retention_policy` callback to omit or redact bodies) and `all_model_calls_recorded=True`. Passing `AgentRecorder(None)` or `enabled=False` disables recording without creating files. Verified Evidattice files append by default (`mode="exclusive"` raises `FileExistsError`; `mode="overwrite"` resets a verified recording in place; non-Evidattice files and symlinks are refused untouched).

Follow [model calls and MCP tools](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/easy-integration.md#model-calls-and-mcp-tools) through the second model call. Appending a tool answer only updates local history. Submit that history to the model. Omitting submission can give FAIL.

Set `all_model_calls_recorded=False` if your host only captures part of its model traffic (leaving model coverage unknown in `gate`). Tool messages carrying `tool_call_id` auto-correlate across shallow copies (such as `dict(msg)`) after `attempt.answer(...)`. The [complete SDK-free example](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/easy-integration.md#complete-sdk-free-host-example) uses a text-returning local tool via `attempt.call(...)` and passes `evidattice gate`.

For [sync or async OpenAI Chat Completions](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/easy-integration.md#native-openai-chat) (including 1-argument `call.choice(sdk_tool_call)` and `any-llm` with Ollama), run `python -m pip install 'evidattice[openai-chat,mcp]==0.5.28'`. See [Integrations](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/integrations.md) for lower-level adapters.

## Record an MCP server without code changes

Set this launch command in your host configuration.

```text
evidattice proxy --record /absolute/path/to/recordings/ -- SERVER_COMMAND ARGUMENT...
```

- Records the MCP boundary (`tools/list`, `tools/call`). `evidattice gate FILE` automatically infers the MCP-only profile (requiring at least one tool call); pass `--expect model,host,mcp` when you want to require host and model coverage too.
- A directory appends launches into `evidattice.sqlite`, and reusing a verified Evidattice file appends to it. Non-Evidattice files are preserved untouched; with `--require-recording` a refused path exits 1 before starting the child, otherwise forwarding continues without capture.
- Retains tool arguments and results by default (`--capture content`); pass `--capture metadata` to omit bodies.
- Needs POSIX pipes. Parent stdio stays blocking, and proxy diagnostics go to stderr with the `evidattice proxy:` prefix.

Details: [Recording proxy](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/proxy.md).

## Inspect and gate

Replace `FILE` with a schema 6 file such as `evidattice-demo.sqlite`.

```sh
evidattice runs FILE --text
evidattice gate FILE --text
evidattice check FILE --text
evidattice turns FILE --last --text
evidattice explain FILE --last --text
evidattice doctor FILE
evidattice doctor FILE --json
```

- Only `gate` gives a verdict: exit 0 pass, 2 fail, 4 unknown. `check` and `doctor` can exit 0 on a recording that fails the gate.
- `evidattice gate`, MCP `gate`, Python `inspect.gate` and `assert_evidence` automatically infer `expect` and `min_activity` from the recording's producers when omitted (host+model: 1 submitted answer occurrence; MCP-only proxy: 1 tool call; host-only `BehaviorRecorder`/pytest: 1 turn). Custom `--min-*` settings need at least one positive count (beyond turns when `model` is expected).
- Local text tools invoked through `attempt.call(...)` or `attempt.acall(...)` compare their text directly in `gate`; non-comparable local dispatches stay unknown by default (or use `--answers mcp` alongside MCP answers).
- The gate checks evidence, not answer quality, and cannot prove that no unobserved call happened.
- `runs`, `check`, `turns`, `explain`, `gate` and `doctor` all accept mutually-exclusive `--json` and `--text` flags (`doctor` defaults to text; the other five default to JSON). `runs --text` shows `demo_case` and environment tags unless `--no-content` is set.
- **Automate with an explicit schema 6 file.** When passing a directory, check the path after `Selected recording:` on stderr. `--timeout` applies per read. See [CLI flags and directory selection](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/inspection.md#cli).

In tests:

```python
from evidattice.testing import assert_evidence

assert_evidence()  # defaults to "evidattice.sqlite"; AssertionError on FAIL or UNKNOWN
```

For MCP inspection, run `python -m pip install 'evidattice[mcp]==0.5.28'` in the active environment. Use the absolute path from `command -v evidattice` in your client with arguments `mcp` and the absolute file path. It serves one schema 6 recording (closed or live WAL) read-only and sees new appended runs immediately. Its `gate` tool returns the verdict; `--allow-content` adds payload reads. Use `evidattice snapshot SOURCE COPY` (with optional `--overwrite`) when you want a frozen portable copy.

## Logging

The library logs under `evidattice` with a `NullHandler` only; your application chooses handlers.

```python
import logging

logging.basicConfig(level=logging.WARNING)
logging.getLogger("evidattice").setLevel(logging.INFO)
```

`INFO`: startup, clean close, snapshots. `WARNING`: capture loss, incomplete close, integration mistakes. `ERROR`: unexpected capture or writer failure. Captured content, paths and SQL are never logged. `evidattice proxy` writes its own diagnostics to stderr.

## Migrate from MCP Flight Recorder

| Before | Now |
|---|---|
| PyPI package `mcp-flightrecorder` | `evidattice` |
| Import `mcp_flightrecorder` | `evidattice` |
| Commands `fr`, `mcp-flightrecorder`, `python -m mcp_flightrecorder` | `evidattice`, `python -m evidattice` |
| Logger `mcp_flightrecorder` | `evidattice` |
| Environment variables `MFR_*` | `EVIDATTICE_*` |

Schema 6 recordings stay readable. The serialized identifiers `mfr.inspect/1`, `mfr.diagnose/1`, `mfr://schema/inspection` and `mfr.proxy` are unchanged. No old aliases are shipped.

## Documentation

| Document | Content |
|---|---|
| [Agent guide](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/agent-guide.md) | Install this revision, record pytest and behavior measurements, and inspect a turn |
| [Easy integration](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/easy-integration.md) | `AgentRecorder`: turns, model calls, tools, retries, streams |
| [Recording proxy](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/proxy.md) | Record one stdio MCP server |
| [Inspection](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/inspection.md) | Readers, CLI, gate, snapshot |
| [MCP inspection](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/mcp-inspection.md) | The read-only MCP server |
| [Capture](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/capture.md) | Core `Recorder` API, limits, shutdown, logging |
| [Integrations](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/integrations.md) | SDK adapters for the core `Recorder` |
| [Examples](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/examples.md) | The runnable examples in `examples/` |
| [Architecture](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/architecture.md), [one-page diagram](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/architecture.html) | Schema 6 modules, data flow and invariants |
| [Testing](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/testing.md), [Releasing](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/releasing.md) | Development |
| [Changelog](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/CHANGELOG.md), [release notes](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/release-notes.md) | History |

## Develop

Run the CI lanes from the checkout root.

```sh
bash tools/ci.sh core          # SDK-free suite, run against a wheel built from the working tree
bash tools/ci.sh integration   # adds the OpenAI and MCP SDK tests
```

Set `EVIDATTICE_PYTHON` to choose the interpreter. Examples are in `examples/` and ship in the source distribution, not the wheel. Runtime code is in `src/evidattice/`. The canonical schema source is `src/evidattice/schema.sql`. See [Testing](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/testing.md).

## License

Apache-2.0. Copyright 2026 Volodymyr Barylyak. See [LICENSE](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/LICENSE) and [NOTICE](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/NOTICE).
