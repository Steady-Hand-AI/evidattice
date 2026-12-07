# Evidattice

**Unreleased source after 0.5.25 · Python 3.11+ · SQLite schema 6**

This page documents the source in this repository. PyPI has 0.5.25, which lacks the [unreleased changes](https://github.com/Steady-Hand-AI/evidattice/blob/main/CHANGELOG.md#unreleased), among them `gate` without flags and the MCP `gate` tool. Until the next release, install from a checkout as below.

Evidattice records what an MCP host actually does: the input it sends to the model, the tool the model chooses, the host's dispatch, the MCP call, and the tool result sent back to the model. The observations and their explicit links go into one portable SQLite file that you can inspect and gate in CI.

- The core and the CLI use only the Python standard library. SDK adapters are optional extras.
- Your host keeps its clients, routing, retries and streams. Capture problems are reported; they do not change what the host does.
- Evidence is never guessed. Equal text, tool names, timestamps or provider IDs do not establish a link.

## Try it

Start in the supplied checkout's root directory, which contains `pyproject.toml`.

```sh
env_dir=$(mktemp -d)
python3 -m venv "$env_dir"
. "$env_dir/bin/activate"
python -m pip install .
evidattice demo
```

The demo needs no credentials, SDK or network. It writes four synthetic recordings and prints the commands to inspect them.

| Recording | `gate` verdict | Exit |
|---|---|---|
| `faithful.sqlite` | PASS: the evidence is consistent | 0 |
| `mutated.sqlite` | FAIL: the submitted answer differs from its recorded source | 2 |
| `incomplete.sqlite` | UNKNOWN: required evidence is missing | 4 |
| `mixed.sqlite` | UNKNOWN by default; PASS with `--answers mcp`, which excludes the validated local answer | 4 / 0 |

Exits 1 and 3 are errors (bad request, unreadable recording), not verdicts. Requires GIL-enabled CPython 3.11 or newer.

## Record from your host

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
- Native model capture supports the async OpenAI Chat Completions client. With the environment active, run `python -m pip install '.[openai-chat,mcp]'` from the checkout root. Other providers use the manual `call.done(response)` path shown above, which does not record streaming.

Details: [Easy integration](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/easy-integration.md). Lower-level adapters, including any-llm with Ollama: [Integrations](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/integrations.md).

## Record an MCP server without code changes

Change the server's launch command in your host configuration:

```text
evidattice proxy --record /absolute/path/to/recordings/ -- SERVER_COMMAND ARGUMENT...
```

- Records the MCP boundary only (`tools/list`, `tools/call`). Check it with `evidattice check FILE --expect mcp`; it cannot pass `gate`, which needs model and host evidence.
- The directory destination gives every launch a new file. With an explicit file, only the first launch records.
- `--capture content` retains bodies. `--require-recording` refuses to start when recording is unavailable.
- Needs POSIX pipes. Diagnostics go to stderr.

Details: [Recording proxy](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/proxy.md).

## Inspect and gate

```sh
evidattice gate run.sqlite --text
evidattice turns run.sqlite --last --text
evidattice explain run.sqlite --last --text
evidattice doctor run.sqlite
```

- Only `gate` gives a verdict: exit 0 pass, 2 fail, 4 unknown. `check` and `doctor` can exit 0 on a recording that fails the gate.
- With no flags `gate` requires model, host and MCP evidence and at least one submitted tool answer. State another policy with `--expect` and the `--min-*` flags.
- A host whose tools are all local reaches UNKNOWN, not PASS.
- The gate checks evidence, not answer quality, and cannot prove that no unobserved call happened.
- Readers print one JSON object; `--text` gives a short human view.

In tests:

```python
from evidattice.testing import assert_evidence

assert_evidence("fresh-test-recording.sqlite")  # AssertionError on FAIL or UNKNOWN
```

For MCP inspection, run `python -m pip install '.[mcp]'` from the checkout root with the environment active. Then launch `evidattice mcp /absolute/path/to/recording.sqlite` from an MCP client. It serves one closed recording read-only. Its `gate` tool returns the verdict; `--allow-content` adds payload reads. For a recording that is still open, run `evidattice snapshot SOURCE COPY` first.

Agents: the [agent guide](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/agent-guide.md) (`docs/agent-guide.md`) has the commands, exit codes, JSON fields and MCP call order on one page.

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
| [Agent guide](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/agent-guide.md) | Commands, exit codes, JSON fields, MCP call order, host configuration |
| [Easy integration](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/easy-integration.md) | `AgentRecorder`: turns, model calls, tools, retries, streams |
| [Recording proxy](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/proxy.md) | Record one stdio MCP server |
| [Inspection](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/inspection.md) | Readers, CLI, gate, snapshot |
| [MCP inspection](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/mcp-inspection.md) | The read-only MCP server |
| [Capture](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/capture.md) | Core `Recorder` API, limits, shutdown, logging |
| [Integrations](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/integrations.md) | SDK adapters for the core `Recorder` |
| [Examples](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/examples.md) | The runnable examples in `examples/` |
| [Architecture](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/architecture.md), [one-page diagram](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/architecture.html) | Modules, data flow, invariants |
| [Testing](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/testing.md), [Releasing](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/releasing.md) | Development |
| [Changelog](https://github.com/Steady-Hand-AI/evidattice/blob/main/CHANGELOG.md), [release notes](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/release-notes.md) | History |

## Develop

Run the CI lanes from the checkout root.

```sh
bash tools/ci.sh core          # SDK-free suite, run against a wheel built from the committed source
bash tools/ci.sh integration   # adds the OpenAI and MCP SDK tests
```

Set `EVIDATTICE_PYTHON` to choose the interpreter. Examples are in `examples/` and ship in the source distribution, not the wheel. Runtime code is in `src/evidattice/`; `sql/schema.sql` is the schema. See [Testing](https://github.com/Steady-Hand-AI/evidattice/blob/main/docs/testing.md).

## License

Apache-2.0. Copyright 2026 Volodymyr Barylyak. See [LICENSE](https://github.com/Steady-Hand-AI/evidattice/blob/main/LICENSE) and [NOTICE](https://github.com/Steady-Hand-AI/evidattice/blob/main/NOTICE).
