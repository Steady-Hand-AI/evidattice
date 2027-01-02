# Evidattice

Evidattice records what Python applications, AI agent hosts, tests, and MCP servers do into portable schema 6 SQLite files, with read-only CLI, Python, and MCP inspection plus deterministic evidence gating.

Requires a POSIX shell, GIL-enabled CPython 3.11+, and SQLite 3.35+ (JSON1, foreign keys, WAL) on a local filesystem.

```sh
env_dir=$(mktemp -d)
python3 -m venv "$env_dir"
. "$env_dir/bin/activate"
python -m pip install evidattice==0.6.0
```

Core and CLI use only the Python standard library; every example runs without a checkout.

## For AI coding agents

Using Claude Code, Codex, Cursor, Windsurf, Cline, VS Code, or headless CI? Start with [Agent setup](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/agent-setup.md) (rules, integration lanes, client configs, 7 runnable recipes, and troubleshooting) or [llms.txt](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/llms.txt).

**Recorded with pytest or `BehaviorRecorder`?** Core `Recorder`, `AgentRecorder`, `BehaviorRecorder`, the pytest plugin, and `evidattice proxy` all write canonical schema 6 SQLite files. The first two walkthroughs query closed recordings over a read-only SQLite connection; the next two inspect them via MCP or the CLI. [Changes in 0.6.0](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/CHANGELOG.md#060)

| Task | Guide |
|---|---|
| [Record a test with pytest](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/agent-guide.md#record-a-test-with-pytest) | Query run ID, turn ID, and call outcome from a closed file. |
| [Record a Python function](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/agent-guide.md#record-typed-behavior-facts) | Record a decimal subtotal, missing tax, and check. |
| [Inspect over MCP](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/mcp-inspection.md#configure-a-host) | Install `mcp` and read the verdict on a closed demo file. |
| [Inspect with the CLI](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/inspection.md#cli) | Run the demo, check a verdict, and read JSON diagnostics. |

## Try the schema 6 demo

```sh
evidattice demo
```

Writes four `demo_case` runs into `evidattice-demo.sqlite` (no SDK, keys, or network):

| `demo_case` | `gate` verdict | Exit |
|---|---|---|
| `faithful` | PASS: evidence is consistent | 0 |
| `mutated` | FAIL: submitted answer differs from recorded source | 2 |
| `incomplete` | UNKNOWN: required evidence is missing | 4 |
| `mixed` | UNKNOWN by default; PASS with `--answers mcp` | 4 / 0 |

Exit 1 = bad request; exit 3 = unreadable or incompatible recording.

## Record from your host

Directory paths resolve to `<dir>/evidattice.sqlite` and append runs by default (`mode="append"`; opt into `mode="exclusive"` or `mode="overwrite"`; foreign files and symlinks are refused untouched).

```python
from evidattice import AgentRecorder

with AgentRecorder("recordings/", strict=True) as rec:
    print(rec.path)
```

- **Defaults:** `path="evidattice.sqlite"`, `capture="content"` (pass `capture="metadata"` or `retention_policy` to omit/redact bodies), `all_model_calls_recorded=True`. `AgentRecorder(None)` or `enabled=False` disables recording with zero files.
- **Tool calls and SDKs:** See [model calls and MCP tools](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/easy-integration.md#model-calls-and-mcp-tools) (`tool_call_id` auto-correlates across shallow copies after `attempt.answer(...)`), install `'evidattice[openai-chat,mcp]==0.6.0'` for [OpenAI Chat, streaming `call.tool_calls`, `attempt.answer_mcp`, and `any-llm`](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/easy-integration.md#native-openai-chat), or see the [SDK-free host example](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/easy-integration.md#complete-sdk-free-host-example) and [Integrations](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/integrations.md).

## Record an MCP server without code changes

```text
evidattice proxy --record /absolute/path/to/recordings/ -- SERVER_COMMAND ARGUMENT...
```

- Captures `tools/list` and `tools/call` at the `mcp` boundary (`--capture content` default; `--capture metadata` omits bodies; `--require-recording` exits `1` before starting the child on refusal).
- Requires POSIX pipes; parent stdio stays blocking and diagnostics log to stderr as `evidattice proxy:`. Details: [Recording proxy](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/proxy.md).

## Inspect and gate

Pass a schema 6 file or a directory (selects newest `.sqlite`; only `evidattice mcp FILE` requires an explicit file):

```sh
evidattice runs FILE --text
evidattice gate FILE --text
evidattice check FILE --text
evidattice turns FILE --last --text
evidattice explain FILE --last --text
evidattice doctor FILE
evidattice doctor FILE --json
```

- **Only `gate` gives a verdict:** `0` PASS, `2` FAIL, `4` UNKNOWN. `check` and `doctor` can exit `0` on a run that fails `gate`.
- **Auto-profile & open WAL:** Omitting `expect`/`min_activity` infers policy from producers and decisions (`model+host` Q&A -> `model_responses >= 1`; tool decisions -> `decision_accountability` + `answer_occurrences >= 1`; proxy -> `tool_calls >= 1`; `BehaviorRecorder`/pytest -> `turns >= 1`). Unmet activity on an open WAL run returns `UNKNOWN` (`run_open`, exit `4`).
- **Local tools:** Text results from `attempt.call`/`attempt.acall` compare directly; structured non-text results (`dict`, `list`, dataclasses, Pydantic models) pass `gate` when serialized and bound with `attempt.answer(..., prepared=True)` (only un-prepared non-text local results stay `UNKNOWN` unless `--answers mcp` is set).
- **Flags:** All six commands accept mutually exclusive `--json` and `--text` (`doctor` defaults to text; others default to JSON). See [CLI reference](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/inspection.md#cli).

In tests, bind `assert_evidence` to a recorder or pass a path with optional `run_id=`:

```python
from evidattice import assert_evidence

assert_evidence(rec)                      # binds to (rec.path, rec.run_id)
assert_evidence("run.sqlite", run_id=rid) # explicit file or directory with run_id=
```

For MCP inspection, install `'evidattice[mcp]==0.6.0'` and configure `["mcp", "/absolute/path/to/evidattice.sqlite"]`. It reads closed or live WAL files read-only, sees appended runs immediately, exposes `gate`, and enables `read_payload` only with `--allow-content`. Use `evidattice snapshot SOURCE COPY` (optional `--overwrite`) for a frozen copy.

## Logging

Logs under `evidattice` (`NullHandler` only); captured content, paths, and SQL are never logged.

```python
import logging
logging.basicConfig(level=logging.WARNING)
logging.getLogger("evidattice").setLevel(logging.INFO)
```

## Migrate from MCP Flight Recorder

| Before | Now |
|---|---|
| `mcp-flightrecorder` / `mcp_flightrecorder` | `evidattice` |
| `fr`, `mcp-flightrecorder`, `python -m mcp_flightrecorder` | `evidattice`, `python -m evidattice` |
| Logger `mcp_flightrecorder`, env `MFR_*` | Logger `evidattice`, env `EVIDATTICE_*` |

Schema 6 recordings and serialized identifiers (`mfr.inspect/1`, `mfr.diagnose/1`, `mfr://schema/inspection`, `mfr.proxy`) remain unchanged.

## Documentation

| Document | Content |
|---|---|
| [Agent setup](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/agent-setup.md), [llms.txt](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/llms.txt) | Setup rules, integration lanes, client configs, 7 runnable recipes, doc index |
| [Agent guide](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/agent-guide.md) | Install 0.6.0, pytest/behavior walkthroughs, exit codes |
| [Easy integration](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/easy-integration.md) | `AgentRecorder`: turns, streaming, `answer_mcp`, local tools, `refuse()` |
| [Recording proxy](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/proxy.md) | Zero-code stdio MCP capture |
| [Inspection](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/inspection.md) | Python `evidattice.inspect`, CLI, `gate`, `doctor`, `snapshot` |
| [MCP inspection](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/mcp-inspection.md) | Read-only MCP server and proxy host config |
| [Capture](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/capture.md) | Core `Recorder`, 8 observation kinds, typed facts, limits |
| [Integrations](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/integrations.md) | Low-level adapters (`openai_chat`, `anyllm_ollama`, MCP 1.x/2.x) |
| [Examples](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/examples.md) | Offline runnable examples in `examples/` |
| [Architecture](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/architecture.md), [one-page diagram](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/architecture.html) | Schema 6 modules, tables, and invariants |
| [Testing](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/testing.md), [Releasing](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/releasing.md) | `assert_evidence`, CI (`core` + `mypy`, `integration`), release workflow |
| [Changelog](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/CHANGELOG.md), [release notes](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/release-notes.md) | Version history and 0.6.0 highlights |

## Develop

```sh
bash tools/ci.sh core          # SDK-free suite + mypy on a working-tree wheel
bash tools/ci.sh integration   # OpenAI and MCP SDK integration tests
```

Set `EVIDATTICE_PYTHON` to pick the interpreter; runtime code lives in `src/evidattice/` (`schema.sql`). See [Testing](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/testing.md).

## License

Apache-2.0. Copyright 2026 Volodymyr Barylyak. See [LICENSE](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/LICENSE) and [NOTICE](https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/NOTICE).
