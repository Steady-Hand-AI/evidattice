# Evidattice

Evidattice records what Python applications, AI agent hosts, tests and MCP servers do into portable schema 6 SQLite files, and provides read-only CLI, Python and MCP inspection with deterministic evidence gating.

Use a POSIX shell, GIL-enabled CPython 3.11+ and SQLite 3.35+ with JSON1, foreign keys and WAL on a local filesystem.

```sh
env_dir=$(mktemp -d)
python3 -m venv "$env_dir"
. "$env_dir/bin/activate"
python -m pip install evidattice==0.6.0
```

The core and CLI use only the standard library. Every example works without a checkout.

## For AI coding agents

Using Claude Code, Codex, Cursor, Windsurf, Cline, VS Code or a headless CI agent? Start with [Agent setup](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/agent-setup.md) (operating rules, 4-lane integration router, copy-paste MCP and proxy configs, 5 pre-tested recipes and self-verification checklist) or load the complete documentation map in [llms.txt](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/llms.txt).

**Recorded with pytest or `BehaviorRecorder`?** Core `Recorder`, `AgentRecorder`, `BehaviorRecorder`, the pytest plugin and `evidattice proxy` all write canonical schema 6 SQLite recordings. The first two walkthroughs query closed recordings with a read-only SQLite connection; the next two inspect them over MCP or the CLI. [Changes in 0.6.0](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/CHANGELOG.md#060)

| Task | What to look for |
|---|---|
| [Record a test with pytest](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/agent-guide.md#record-a-test-with-pytest) | Query the run ID, turn ID and native call outcome from a closed file. |
| [Record a Python function](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/agent-guide.md#record-typed-behavior-facts) | Record a decimal subtotal, missing tax and check with the base install. |
| [Inspect a recording over MCP](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/mcp-inspection.md#configure-a-host) | Install the `mcp` extra and ask the inspector for the verdict on a closed demo file. |
| [Inspect a recording with the CLI](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/inspection.md#cli) | Run the demo, check a verdict and read diagnostics as JSON. |

## Try the schema 6 demo

```sh
evidattice demo
```

No credentials, SDK or network needed. It writes four `demo_case` runs into `evidattice-demo.sqlite` and prints `--run` commands to inspect them.

| `demo_case` | `gate` verdict | Exit |
|---|---|---|
| `faithful` | PASS: the evidence is consistent | 0 |
| `mutated` | FAIL: the submitted answer differs from its recorded source | 2 |
| `incomplete` | UNKNOWN: required evidence is missing | 4 |
| `mixed` | UNKNOWN by default; PASS with `--answers mcp`, which excludes the validated local answer | 4 / 0 |

Exit 1 means a bad request. Exit 3 means the recording could not be read.

## Record from your host

Directory paths resolve to `<dir>/evidattice.sqlite` and append new runs automatically. The context manager closes the recording on exit.

```python
from evidattice import AgentRecorder

with AgentRecorder("recordings/", strict=True) as rec:
    print(rec.path)
```

- **Defaults:** `path="evidattice.sqlite"`, `capture="content"` (pass `capture="metadata"` or a `retention_policy` callback to omit or redact bodies), `all_model_calls_recorded=True` (set `False` for partial model capture), `mode="append"` (`mode="exclusive"` raises `FileExistsError`; `mode="overwrite"` resets a verified recording in place; non-Evidattice files and symlinks are refused untouched). `AgentRecorder(None)` or `enabled=False` disables recording without creating files.
- **Tool calls, streaming and MCP:** Follow [model calls and MCP tools](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/easy-integration.md#model-calls-and-mcp-tools). Direct Q&A turns with 0 tool calls pass `gate` via `model_responses >= 1`; turns with tool decisions require every non-refused/non-deferred decision to be answered in a later model request (`decision_accountability`). Tool messages with `tool_call_id` auto-correlate across shallow copies (`dict(msg)`) after `attempt.answer(...)`.
- **SDKs and local tools:** Install `python -m pip install 'evidattice[openai-chat,mcp]==0.6.0'` for [sync/async OpenAI Chat, streaming `call.tool_calls`, `attempt.answer_mcp`, and `any-llm` with Ollama](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/easy-integration.md#native-openai-chat). See the [complete SDK-free example](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/easy-integration.md#complete-sdk-free-host-example) for local `attempt.call(...)` and [Integrations](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/integrations.md) for lower-level adapters.

## Record an MCP server without code changes

Wrap any stdio MCP server in your host configuration:

```text
evidattice proxy --record /absolute/path/to/recordings/ -- SERVER_COMMAND ARGUMENT...
```

- Captures `tools/list` and `tools/call` at the `mcp` boundary with `--capture content` by default (pass `--capture metadata` to omit bodies).
- Directories resolve to `evidattice.sqlite` and append across launches; non-Evidattice files and symlinks are preserved untouched (`--require-recording` exits 1 before starting the child).
- Needs POSIX pipes; parent stdio stays blocking and diagnostics print to stderr with the `evidattice proxy:` prefix. Details: [Recording proxy](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/proxy.md).

## Inspect and gate

Replace `FILE` with a schema 6 file (such as `evidattice-demo.sqlite`) or a recording directory.

```sh
evidattice runs FILE --text
evidattice gate FILE --text
evidattice check FILE --text
evidattice turns FILE --last --text
evidattice explain FILE --last --text
evidattice doctor FILE
evidattice doctor FILE --json
```

- **Only `gate` gives a verdict:** exit `0` PASS, `2` FAIL, `4` UNKNOWN. `check` and `doctor` can exit `0` on a run that fails `gate`.
- **Decision-aware auto-profile:** When `expect` and `min_activity` are omitted, `gate` and `assert_evidence` infer the policy from recorded producers and decisions (`model+host` with 0 answerable decisions -> `model_responses >= 1`; with tool decisions -> `decision_accountability` + `answer_occurrences >= 1`; `mcp`-only proxy -> `tool_calls >= 1`; `host`-only `BehaviorRecorder`/pytest -> `turns >= 1`).
- **Live open WAL runs:** Unmet activity on an open run (`close_state == "open"`) returns `UNKNOWN` (`run_open`, exit `4`) with `close="open"` in text headers, never a false `FAIL`.
- **Directories vs explicit files:** CLI commands, Python `inspect.*` readers and `assert_evidence` all accept either a file or a directory (selecting the newest `.sqlite` file; CLI prints `Selected recording:` on stderr). Only `evidattice mcp FILE` requires an explicit file. See [CLI flags and directory selection](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/inspection.md#cli).
- All six inspection commands accept mutually exclusive `--json` and `--text` (`doctor` defaults to text; the other five default to JSON). Local text tools invoked via `attempt.call`/`attempt.acall` compare directly in `gate`; non-comparable local dispatches stay `UNKNOWN` unless `--answers mcp` is set.

In tests, bind `assert_evidence` directly to a recorder instance (or pass a file/directory path):

```python
from evidattice import assert_evidence

assert_evidence(rec)  # binds to (rec.path, rec.run_id); AssertionError on FAIL or UNKNOWN
```

For MCP inspection, run `python -m pip install 'evidattice[mcp]==0.6.0'` and pass the absolute path from `command -v evidattice` with `["mcp", "/absolute/path/to/evidattice.sqlite"]`. It reads closed or live WAL recordings read-only, sees appended runs immediately, exposes `gate` for verdicts, and adds `read_payload` only with `--allow-content`. Use `evidattice snapshot SOURCE COPY` (optional `--overwrite`) for a frozen portable copy.

## Logging

The library logs under `evidattice` with a `NullHandler` only; captured content, paths and SQL are never logged.

```python
import logging

logging.basicConfig(level=logging.WARNING)
logging.getLogger("evidattice").setLevel(logging.INFO)
```

## Migrate from MCP Flight Recorder

| Before | Now |
|---|---|
| PyPI package `mcp-flightrecorder` | `evidattice` |
| Import `mcp_flightrecorder` | `evidattice` |
| Commands `fr`, `mcp-flightrecorder`, `python -m mcp_flightrecorder` | `evidattice`, `python -m evidattice` |
| Logger `mcp_flightrecorder` | `evidattice` |
| Environment variables `MFR_*` | `EVIDATTICE_*` |

Schema 6 recordings stay readable; serialized identifiers (`mfr.inspect/1`, `mfr.diagnose/1`, `mfr://schema/inspection`, `mfr.proxy`) are unchanged.

## Documentation

| Document | Content |
|---|---|
| [Agent setup](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/agent-setup.md), [llms.txt](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/llms.txt) | Autonomous agent onboarding, 4-lane router, client configs, 5 recipes, full doc index |
| [Agent guide](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/agent-guide.md) | Install 0.6.0, record pytest and behavior measurements, inspect a turn, exit codes |
| [Easy integration](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/easy-integration.md) | `AgentRecorder`: turns, streaming `call.tool_calls`, `answer_mcp`, local tools, retries |
| [Recording proxy](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/proxy.md) | Zero-code stdio MCP server capture |
| [Inspection](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/inspection.md) | Python `evidattice.inspect`, CLI, decision-aware gate, `doctor`, `snapshot` |
| [MCP inspection](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/mcp-inspection.md) | Read-only MCP inspection server and proxy host config |
| [Capture](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/capture.md) | Core `Recorder` API, 8 observation kinds, typed facts, limits, shutdown |
| [Integrations](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/integrations.md) | Low-level SDK adapters (`openai_chat`, `anyllm_ollama`, MCP 1.x/2.x) |
| [Examples](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/examples.md) | Offline runnable examples in `examples/` |
| [Architecture](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/architecture.md), [one-page diagram](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/architecture.html) | Schema 6 modules, tables, data flow and invariants |
| [Testing](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/testing.md), [Releasing](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/releasing.md) | `assert_evidence(rec)`, CI (`core` + `mypy`, `integration`), compatibility, release workflow |
| [Changelog](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/CHANGELOG.md), [release notes](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/release-notes.md) | Version history and 0.6.0 highlights |

## Develop

Run the working-tree CI lanes from the checkout root:

```sh
bash tools/ci.sh core          # SDK-free suite + mypy on a wheel built from the working tree
bash tools/ci.sh integration   # OpenAI and MCP SDK integration tests
```

Set `EVIDATTICE_PYTHON` to choose the interpreter. Runtime code lives in `src/evidattice/` with canonical schema `src/evidattice/schema.sql`; examples ship in the sdist under `examples/`. See [Testing](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/testing.md).

## License

Apache-2.0. Copyright 2026 Volodymyr Barylyak. See [LICENSE](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/LICENSE) and [NOTICE](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/NOTICE).
