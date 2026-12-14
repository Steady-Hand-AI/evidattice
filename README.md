# Evidattice

Evidattice records what Python applications, tests and MCP hosts do. It stores the evidence in portable SQLite files.

Use a POSIX shell, GIL-enabled CPython 3.11+ and SQLite 3.35+ with JSON1, foreign keys and WAL on a local filesystem. Start in an empty directory.

```sh
env_dir=$(mktemp -d)
python3 -m venv "$env_dir"
. "$env_dir/bin/activate"
python -m pip install evidattice==0.5.27
```

Choose one task. The core and CLI use only the standard library. Each example works without a checkout.

| Task | What to look for |
|---|---|
| [Record a test with pytest](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/agent-guide.md#record-a-test-with-pytest) | Find the run, execution and native call outcome for a two-line test. |
| [Record a Python function](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/agent-guide.md#record-typed-behavior-facts) | Read a decimal subtotal and missing tax with the base install. |
| [Inspect a recording over MCP](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/mcp-inspection.md#configure-a-host) | Install the MCP extra and ask the inspector for the verdict on a closed demo file. |
| [Inspect a recording with the CLI](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/inspection.md#cli) | Run the demo, check a verdict and get diagnostics as JSON. |

The MCP host `Recorder` writes SQLite schema 6. `BehaviorRecorder` writes SQLite schema 7 for scenario events and typed measurements. Local adapters can observe HTTP requests, database transactions, committed rows, worker queues and simulated effects. [Changes in 0.5.27](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/CHANGELOG.md#0527)

## Try the schema 6 demo

```sh
evidattice demo
```

The demo needs no credentials, SDK or network. It writes four synthetic recordings and prints the commands to inspect them.

| Recording | `gate` verdict | Exit |
|---|---|---|
| `faithful.sqlite` | PASS: the evidence is consistent | 0 |
| `mutated.sqlite` | FAIL: the submitted answer differs from its recorded source | 2 |
| `incomplete.sqlite` | UNKNOWN: required evidence is missing | 4 |
| `mixed.sqlite` | UNKNOWN by default; PASS with `--answers mcp`, which excludes the validated local answer | 4 / 0 |

Exit 1 means a bad request. Exit 3 means the recording could not be read.

Follow the [committed rows walkthrough](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/agent-guide.md#observe-committed-rows-with-schema-7) to run the same function with capture off and on, then open a read-only copy of the closed schema 7 recording. With a one-row limit, one committed match gives a complete count of `1`. Two matches exceed the limit. The ledger still holds both rows, but the recorded count is `NULL` because the total is unknown.

## Record from your host

This **async host fragment** ends after appending the tool answer. Your host still needs to submit it to the model. See the [complete SDK-free example](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/easy-integration.md#complete-sdk-free-host-example) for the second model call. That example uses a local tool. Its recording gives UNKNOWN under the default MCP gate policy.

```python
from evidattice.easy import AgentRecorder

rec = AgentRecorder("recordings/", capture="metadata")
rec.start()
conversation = rec.conversation("chat-123")
tools = rec.mcp(native_session, kind="session")
try:
    with conversation.turn(user_input):
        with conversation.model_call(payload) as call:
            response = await existing_model_call(payload)
            call.done(response)
        name, arguments = parse_selected_tool(response)
        choice = call.choice(name, arguments)
        with choice.run() as attempt:
            result = await tools.call_tool(name, arguments)
        messages.append(attempt.answer(make_tool_message(result)))
finally:
    conversation.close()
    closed = await rec.aclose()
```

`native_session`, the model call, parsing and message formatting are your host's own code.

- A destination ending in `/` writes a new file per start. A fixed file name raises `FileExistsError` on the second start. `path=None` disables recording.
- Pass `strict=True` while integrating so wiring mistakes raise. Otherwise the host keeps running and each kind of mistake is logged once at `WARNING` and listed in `rec.diagnostics`.
- `capture="metadata"` omits bodies; `capture="content"` retains them.
- Native model capture supports the async OpenAI Chat Completions client. With the environment active, run `python -m pip install 'evidattice[openai-chat,mcp]==0.5.27'`. Other providers use the manual `call.done(response)` path shown above, which does not record streaming.

Details: [Easy integration](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/easy-integration.md). Lower-level adapters, including any-llm with Ollama: [Integrations](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/integrations.md).

## Record an MCP server without code changes

Change the server's launch command in your host configuration:

```text
evidattice proxy --record /absolute/path/to/recordings/ -- SERVER_COMMAND ARGUMENT...
```

- Records the MCP boundary only (`tools/list`, `tools/call`). Check it with `evidattice check FILE --expect mcp`; it cannot pass `gate`, which needs model and host evidence.
- The directory destination gives every launch a new file. With an explicit file, only the first launch records.
- `--capture content` retains bodies. `--require-recording` refuses to start when recording is unavailable.
- Needs POSIX pipes. Diagnostics go to stderr.

Details: [Recording proxy](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/proxy.md).

## Inspect and gate

Replace `FILE` with a schema 6 file such as `faithful.sqlite` in the demo directory. These readers refuse schema 7 with `incompatible_profile` (exit 3).

```sh
evidattice gate FILE --text
evidattice turns FILE --last --text
evidattice explain FILE --last --text
evidattice doctor FILE
evidattice doctor FILE --json
```

- Only `gate` gives a verdict: exit 0 pass, 2 fail, 4 unknown. `check` and `doctor` can exit 0 on a recording that fails the gate.
- The CLI and MCP `gate` default to `--expect model,host,mcp --min-answer-occurrences 1`. This requires model, host and MCP evidence and at least one submitted tool answer. State another policy with `--expect` and the `--min-*` flags.
- A host whose tools are all local reaches UNKNOWN, not PASS.
- The gate checks evidence, not answer quality, and cannot prove that no unobserved call happened.
- `gate`, `turns` and `explain` default to JSON and accept `--text`. `doctor` defaults to text. Use `evidattice doctor FILE --json` for automation.
- These four commands can choose a file from a directory. To inspect it again, reuse the path printed after `Selected recording:` on stderr. `--timeout` applies per read. See [CLI flags and directory selection](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/inspection.md#cli).

In tests:

```python
from evidattice.testing import assert_evidence

assert_evidence("fresh-test-recording.sqlite")  # AssertionError on FAIL or UNKNOWN
```

For MCP inspection, run `python -m pip install 'evidattice[mcp]==0.5.27'` in the active environment. Use the absolute path from `command -v evidattice` in your client with arguments `mcp` and the absolute file path. It serves one closed recording read-only. Its `gate` tool returns the verdict; `--allow-content` adds payload reads. For a recording that is still open, run `evidattice snapshot SOURCE COPY` first.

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
| [Agent guide](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/agent-guide.md) | Install this revision, read schema 7 measurements and inspect a schema 6 turn |
| [Easy integration](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/easy-integration.md) | `AgentRecorder`: turns, model calls, tools, retries, streams |
| [Recording proxy](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/proxy.md) | Record one stdio MCP server |
| [Inspection](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/inspection.md) | Readers, CLI, gate, snapshot |
| [MCP inspection](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/mcp-inspection.md) | The read-only MCP server |
| [Capture](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/capture.md) | Core `Recorder` API, limits, shutdown, logging |
| [Integrations](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/integrations.md) | SDK adapters for the core `Recorder` |
| [Examples](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/examples.md) | The runnable examples in `examples/` |
| [Architecture](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/architecture.md), [one-page diagram](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/architecture.html) | Schema 6 modules, data flow and invariants |
| [Testing](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/testing.md), [Releasing](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/releasing.md) | Development |
| [Changelog](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/CHANGELOG.md), [release notes](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/release-notes.md) | History |

## Develop

Run the CI lanes from the checkout root.

```sh
bash tools/ci.sh core          # SDK-free suite, run against a wheel built from the committed source
bash tools/ci.sh integration   # adds the OpenAI and MCP SDK tests
```

Set `EVIDATTICE_PYTHON` to choose the interpreter. Examples are in `examples/` and ship in the source distribution, not the wheel. Runtime code is in `src/evidattice/`. The schema sources are `sql/schema.sql` and `sql/schema_behavior.sql`. See [Testing](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/docs/testing.md).

## License

Apache-2.0. Copyright 2026 Volodymyr Barylyak. See [LICENSE](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/LICENSE) and [NOTICE](https://github.com/Steady-Hand-AI/evidattice/blob/0.5.27/NOTICE).
