# Examples

Runnable offline examples ship in `examples/` in the source tree and source distribution (`evidattice-0.6.0.tar.gz`), not inside the wheel. Every example uses deterministic local peers with no API keys or network calls.

Check out tag `0.6.0` or unpack `evidattice-0.6.0.tar.gz`, then run from the directory containing `pyproject.toml`:

```sh
env_dir=$(mktemp -d)
python3 -m venv "$env_dir"
. "$env_dir/bin/activate"
python -m pip install '.[openai-chat,mcp]'
python examples/tool_roundtrip.py --output run.sqlite
```

Existing verified Evidattice files append a new run by default (and directory paths resolve to `evidattice.sqlite`). Use a fresh filename when isolating one run.

| File | Extra / deps | Shows |
|---|---|---|
| `quickstart.py PATH` | none | Core `Recorder` emitting one `host.tool_result` observation (accepts file or directory) |
| `agent_recorder.py --output PATH` | none | `AgentRecorder` defaults with a text-comparable local `attempt.call(...)` passing `evidattice gate`; `--disabled` runs with zero files |
| `regression/test_host.py` | none | `unittest` suite pairing `assert_evidence` with independent application assertions (`regression/host.py`) |
| `tool_roundtrip.py --output FILE` | `openai-chat`, `mcp` | Core `Recorder` + OpenAI/MCP adapters with declared preparation; `--no-capture` disables recording |
| `openai_mcp.py --case NAME --output FILE` | `openai-chat`, `mcp` | `AgentRecorder` with top-level imports, 1-arg `call.choice(selected)`, `attempt.answer_mcp(..., transform=...)`, and `assert_evidence` across 6 cases (`openai_mcp_peers.py`) |
| `inspect_recording.py FILE` | `mcp` | Launches `evidattice mcp` on a recording (`--allow-content` reads one retained payload window) |
| `proxy_server.py` | `mcp` | Deterministic stdio MCP server (`answer({}) -> "42"`) for [Recording proxy](proxy.md) |
| `pydantic_openai.py FILE` | `pydantic-ai`, `openai-chat` | Recording OpenAI Chat under Pydantic AI with a mocked local response |
| `fast_agent.py`, `fastmcp_session.py`, `mcp_agent_session.py` | host framework | Framework attachment helpers ([Integrations](integrations.md#host-framework-examples)) |

## `tool_roundtrip.py`

The MCP tool returns `42`; the host submits `Tool result: 42` with a declared preparation.

```sh
evidattice gate run.sqlite --text
evidattice turns run.sqlite --last --text
evidattice explain run.sqlite --last --text
```

Pass `--expect` or `--min-*` flags (for example `--expect model,host,mcp --min-turns 1 --min-model-requests 2 --min-model-responses 2 --min-decisions 1 --min-tool-calls 1 --min-answer-occurrences 1`) when asserting exact counts beyond the auto-inferred policy.

- `gate` passes because the preparation is declared and validated; the turn still flags `text_mismatch: true` because raw texts differ.
- `explain --model-call` on call 1 shows the decision, MCP operation, and `transformed_from` link; call 2 shows `input_answers` (`text_equal: false`) and the `inserted_into` link at `/messages/2/content`.
- `python examples/inspect_recording.py run.sqlite` inspects the two model calls and raw mismatch over MCP (it does not call `gate`).

## `openai_mcp.py` cases

Prints separate `evidence` (`assert_evidence`) and `application` outcomes:

| Case | Submitted content | Evidence | Application | Exit |
|---|---|---|---|---|
| `single` | String `42` | PASS | PASS | 0 |
| `multiple` | Ordered text parts `4`, `2` | PASS | PASS | 0 |
| `tool-error` | String `Tool unavailable` | PASS | PASS | 0 |
| `prepared` | Declared string `Tool result: 4 \| 2` | PASS | PASS | 0 |
| `joined` | Undeclared string `42` instead of two parts | FAILED | FAILED | 2 |
| `unsupported` | Mixed text + image result, refused before request 2 | FAILED | PASS | 2 |

Declared preparation explains a transformation; it never establishes application correctness. Keep independent application assertions.
