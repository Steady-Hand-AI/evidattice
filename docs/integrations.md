# Integrations

Low-level adapters for core [`Recorder`](capture.md). Each wraps a host-owned callable or session and returns native results unchanged while the host keeps routing, retries, and cleanup. Most hosts should use [`AgentRecorder`](easy-integration.md), which wraps these adapters automatically (including sync/async `create=`, streaming `call.tool_calls`, and zero-SDK `attempt.answer_mcp(...)`).

| Module in `evidattice.integrations` | Entry point | Extra |
|---|---|---|
| `openai_chat` | `wrap_model(recorder, native_create, *, instance_id, retention_policy=None, record_usage=False)` (`AsyncOpenAI` async-only; use `AgentRecorder` for sync `OpenAI`) | `openai-chat` (`openai>=3.35.1`) |
| `anyllm_ollama` | `wrap_model(recorder, native_acompletion, *, instance_id, retention_policy=None)` | `anyllm-ollama` (`any-llm-sdk[ollama]>=1.29.0`, `ollama>=0.6.3`, `openai>=1.75.0`) |
| `mcp_client` | `wrap_mcp(recorder, native_client, *, client_id, server_key=None, retention_policy=None)` | `mcp` (`mcp>=2.3.0`, `mcp-types>=2.3.0`, `httpx2>=2.15.1`, `anyio>=4.0`) |
| `mcp_session` | `wrap_session(recorder, native_session, *, client_id, server_key=None, retention_policy=None)` | `mcp-session` (`mcp>=2.3.0`, `mcp-types>=2.3.0`, `httpx2>=2.15.1`, `anyio>=4.0`) |
| `mcp_session_legacy` | `wrap_session(...)`, same arguments | `mcp-session-legacy` (`mcp>=1.23.1,<2`, `httpx>=0.27`, `anyio>=4.0`) |

MCP 1.x and MCP 2.x cannot share an environment.

## Rules common to all adapters

- Scope is captured when the wrapped callable is invoked; un-awaited coroutines record nothing.
- Native return values, exceptions, and cancellation propagate unchanged. Capture losses appear in evidence receipts and `losses` (never raised over native outcomes).
- Invalid adapter arguments or reused evidence objects fail before native work begins.
- Attribution is always explicit — never guessed from provider IDs, names, or equal arguments.

## Evidence objects

Pass a fresh evidence object per call via `evidence=`:

- `ModelEvidence`: `request` receipt, `response` receipt, `decisions` (each `ModelDecision` exposes `choice_index`, `tool_index`, `provider_ref`, `id`, `name`, `arguments_raw`, `arguments`, and `receipt`), and `losses` (including `empty_choices` when a provider returns zero choices).
- `OperationEvidence`: `start` receipt, `terminal` receipt, and `losses` (shared across all three MCP adapters).
- Pass a decision's receipt via `decision=` on an MCP call, or run inside `rec.dispatch(...)`, to attribute the operation.
- Pass `annotations=` and `insertions=` on model calls as defined in [Capture observations](capture.md#observations).

## OpenAI Chat

```python
from evidattice.integrations.openai_chat import ModelEvidence, wrap_model

create = wrap_model(recorder, native_client.chat.completions.create, instance_id="primary-model")
evidence = ModelEvidence()
response = await create(
    model="chosen-model",
    messages=[{"role": "user", "content": "Hello"}],
    annotations=[{"bindings": [], "unresolved": [], "complete": True}],
    evidence=evidence,
)
```

Wrapped signature: `create(*, evidence=None, annotations=None, insertions=(), **sdk_kwargs)`.

- **Async only (`AsyncOpenAI`):** `openai_chat.wrap_model` wraps the async `AsyncOpenAI.chat.completions.create` method. For synchronous `OpenAI` clients (normal or streaming), use [`AgentRecorder`](easy-integration.md#native-openai-chat) with `create=client.chat.completions.create`.
- SDK arguments forward unchanged (`extra_headers`, `extra_query`, and `timeout` are excluded from the recorded request). Legacy function forms or overriding `extra_body` still reach the SDK but prevent an authoritative request record.
- **Streams:** Returned proxies support iteration, context management, and close without prefetching or draining. Early close, error, and cancellation stay distinct. Bounds: 1 MiB raw chunks, 1 MiB pending tool fragments, 64 choices, 64 tool keys; exceeding a bound marks the aggregate partial while native streaming continues.
- **`AgentRecorder` parity:** Supports both sync and async OpenAI `create=` callables (normal and streaming), exposes assembled `ModelDecision` metadata via `call.tool_calls`, and backfills partial streaming deltas in 1-arg `call.choice(delta)`.

### Usage counts

`record_usage=True` records `prompt_tokens`, `cached_tokens`, and `cache_write_tokens` on `model.response` regardless of body retention (never forwarded to the provider). For streams, pass `stream_options={"include_usage": True}` and consume the final empty-`choices` usage chunk.

Query usage counts from a closed recording (`RUN_ID` from `evidattice runs`; start with sequence `-1`):

```sh
evidattice sql "run.sqlite" "
SELECT sequence, event_id, model_call_id,
       json_extract(details_json, '$.usage.prompt_tokens') AS prompt_tokens,
       json_extract(details_json, '$.usage.cached_tokens') AS cached_tokens,
       json_extract(details_json, '$.usage.cache_write_tokens') AS cache_write_tokens,
       CASE
         WHEN json_type(details_json, '$.usage.prompt_tokens') = 'integer'
          AND json_type(details_json, '$.usage.cached_tokens') = 'integer'
          AND json_extract(details_json, '$.usage.prompt_tokens') > 0
          AND json_extract(details_json, '$.usage.cached_tokens') >= 0
          AND json_extract(details_json, '$.usage.cached_tokens')
              <= json_extract(details_json, '$.usage.prompt_tokens')
         THEN 1.0 * json_extract(details_json, '$.usage.cached_tokens')
              / json_extract(details_json, '$.usage.prompt_tokens')
       END AS read_fraction
FROM observed_events
WHERE run_id = ? AND kind = 'model.response' AND sequence > ?
ORDER BY sequence
" --params '["RUN_ID", -1]' --limit 100
```

## AnyLLM with Ollama

```python
from evidattice.integrations.anyllm_ollama import wrap_model

acompletion = wrap_model(recorder, provider.acompletion, instance_id="ollama-model")
```

Wrapped signature: `create(*native_args, evidence=None, annotations=None, insertions=(), **native_kwargs)`.

- `messages` must be a list. `timeout` and `session_label` are excluded from recorded model input.
- Recorded option keys: `num_keep`, `seed`, `num_predict`, `top_k`, `top_p`, `min_p`, `typical_p`, `repeat_last_n`, `temperature`, `repeat_penalty`, `presence_penalty`, `frequency_penalty`, `stop`, `num_ctx`, `num_batch`.
- Async streams support async iteration and `aclose`. Through [`AgentRecorder`](easy-integration.md#native-openai-chat), both **sync and async** `any-llm` `create=` callables are supported (sanitizing sync request templates cleanly without requiring `openai.Stream`, and honoring provider `tool_terminal_reasons`).

## MCP

```text
# mcp_client (MCP 2 Client)
wrapped.list_tools(*, evidence=None, cursor=None, meta=None, cache_mode="use")
wrapped.call_tool(name, arguments=None, read_timeout_seconds=None, progress_callback=None, *,
                  evidence=None, decision=None, input_responses=None, request_state=None, meta=None)

# mcp_session (MCP 2 ClientSession)
wrapped.list_tools(*, params=None, evidence=None)
wrapped.call_tool(name, arguments=None, read_timeout_seconds=None, progress_callback=None, *,
                  input_responses=None, request_state=None, meta=None, allow_input_required=False,
                  allow_claimed=False, evidence=None, decision=None)

# mcp_session_legacy (MCP 1.23.1 ClientSession)
wrapped.list_tools(cursor=None, *, params=None, evidence=None)
wrapped.call_tool(name, arguments=None, read_timeout_seconds=None, progress_callback=None, *,
                  meta=None, evidence=None, decision=None)
```

- Each executed call writes `mcp.request` and `mcp.response`, keeping `ok`, `tool_error`, `protocol_error`, `timeout`, `transport_error`, `cancelled`, and `local_error` distinct.
- MCP 2 input-required results record as incomplete. `resolution` stays `unknown` unless positively observed.
- When using `AgentRecorder`, use `attempt.answer_mcp(result, transform=...)` to format and bind complete MCP results containing nonempty text-only content blocks (including MCP 2.x results that also populate `structured_content` / `structuredContent`) without importing `mcp_types`.

## Retention callbacks

Every adapter accepts a synchronous `retention_policy(kind, payload, context)` returning a [retention mapping](capture.md#retention) on detached copies (native arguments and results are never mutated):

| Adapter | `kind` | `context` keys |
|---|---|---|
| Model | `model.request`, `model.tool_call`, `model.response` | `instance_id`, `choice_index`, `tool_index`, `name`, `provider_ref` |
| MCP | `mcp.request`, `mcp.response` | `client_id`, `server_key`, `method`, `name` |

```python
def retain_mcp(kind, payload, context):
    if context["method"] == "tools/list":
        return {"policy_id": "discovery-omit", "omitted_reason": "not-retained"}
    if context["name"] == "lookup_customer":
        replacement = {"arguments": {"redacted": True}} if kind == "mcp.request" else {"redacted": True}
        return {"policy_id": "customer-redaction", "retained": replacement, "redacted": True}
    return {"policy_id": "keep-observed", "retained": payload}

observed = wrap_mcp(recorder, native_client, client_id="customer-tools",
                    server_key="customer-service", retention_policy=retain_mcp)
```

- Retained `model.request` payloads must keep `/messages` with the original message count (and `/tools` if submitted).
- Invalid returns or exceptions store no body (`policy_id="adapter_policy_error"`, `omitted_reason="retention_policy_failed"`) without affecting native calls; `capture="metadata"` always omits bodies; comparisons always run on original values.

## Host framework examples

| Example | Attachment |
|---|---|
| `examples/fast_agent.py` | `make_recorded_llm_factory(recorder, model_spec, *, instance_prefix)` for `fast-agent`'s `attach_llm` |
| `examples/fastmcp_session.py` | `attach_session(recorder, native_session, *, client_id, server_key=None)` on a FastMCP session (reattach on reconnect) |
| `examples/mcp_agent_session.py` | `make_session_init_hook(recorder, *, client_id, server_key=None)` for `mcp-agent` 0.2 (MCP 1.x) |
| `examples/pydantic_openai.py` | OpenAI callable under Pydantic AI with a mocked local response |
