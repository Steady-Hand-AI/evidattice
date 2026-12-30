# Examples

The examples are in `examples/` in the source tree and the source distribution, not in the wheel. They use deterministic local peers: no credentials, no network service.

Check out tag `0.5.28` or unpack `evidattice-0.5.28.tar.gz`. Start in the directory containing `pyproject.toml`.

```sh
env_dir=$(mktemp -d)
python3 -m venv "$env_dir"
. "$env_dir/bin/activate"
python -m pip install '.[openai-chat,mcp]'
python examples/tool_roundtrip.py --output run.sqlite
```

Existing verified Evidattice recordings append a new run by default; use a fresh file when you want to isolate one run.

| File | Needs | Shows |
|---|---|---|
| `quickstart.py FILE` | nothing | One explicit host observation with the core `Recorder` |
| `agent_recorder.py --output FILE` | nothing | `AgentRecorder` defaults (`capture="content"`, `all_model_calls_recorded=True`) with a text-comparable local tool that passes `evidattice gate`; `--disabled` runs without recording |
| `regression/test_host.py` | nothing | `assert_evidence` next to independent application assertions in a `unittest` suite |
| `tool_roundtrip.py --output FILE` | openai, mcp, httpx2 | Core `Recorder` and adapters: two model calls, one MCP tool call, a prepared answer; `--no-capture` runs the same host without recording |
| `openai_mcp.py --case NAME --output FILE` | openai, mcp, httpx2 | The same flow on `AgentRecorder` using default settings and 1-argument `call.choice(selected)`, with the six cases below; peers are in `openai_mcp_peers.py` |
| `inspect_recording.py FILE` | mcp | Launches `evidattice mcp` on an existing recording. `--allow-content` reads one payload |
| `proxy_server.py` | mcp | A stdio MCP server (`answer({})` returns `42`) for the [recording proxy](proxy.md) |
| `pydantic_openai.py FILE` | pydantic-ai, openai, httpx2 | A Pydantic AI run with a mocked OpenAI response |
| `fast_agent.py`, `fastmcp_session.py`, `mcp_agent_session.py` | the host framework | Attachment helpers, described in [Integrations](integrations.md) |

## `tool_roundtrip.py`

The tool returns `42`; the host submits `Tool result: 42` and declares that preparation.

```sh
evidattice gate run.sqlite --expect model,host,mcp --min-turns 1 --min-model-requests 2 \
    --min-model-responses 2 --min-decisions 1 --min-tool-calls 1 --min-answer-occurrences 1 --text
evidattice turns run.sqlite --last --text
evidattice explain run.sqlite --last --text
```

- The gate passes: the preparation is declared and validated. The turn still carries `text_mismatch: true`, because the raw texts differ.
- `explain --model-call` on the first call shows the decision, the MCP operation and the `transformed_from` link from the result to the prepared text.
- On the second call it shows the submitted answer under `input_answers` with `text_equal: false`, and the `inserted_into` link at `/messages/2/content`.
- `tools/list` discovery is a separate operation with no model decision.

`python examples/inspect_recording.py run.sqlite` expects the two model calls and raw text mismatch from `tool_roundtrip.py`. It does not call `gate`.

## `openai_mcp.py` cases

The script prints an `evidence` outcome (from `assert_evidence`) and a separate `application` outcome.

| Case | Submitted content | Evidence | Application | Exit |
|---|---|---|---|---|
| `single` | String `42` | PASS | PASS | 0 |
| `multiple` | Ordered text parts `4`, `2` | PASS | PASS | 0 |
| `tool-error` | String `Tool unavailable` | PASS | PASS | 0 |
| `prepared` | Declared string `Tool result: 4 \| 2` | PASS | PASS | 0 |
| `joined` | Undeclared string `42` instead of two parts | FAILED | FAILED | 2 |
| `unsupported` | Mixed text and image result, refused before the second request | FAILED | PASS | 2 |

A declared preparation explains a difference; it does not make the answer correct. Keep the application assertion.
