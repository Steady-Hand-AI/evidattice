# Integrations

Adapters for the core [`Recorder`](capture.md). Each one wraps a callable or session that your host already owns and returns the native result unchanged. The host keeps routing, retries and cleanup. [`AgentRecorder`](easy-integration.md) uses these adapters for you.

| Module in `evidattice.integrations` | Entry point | Extra |
|---|---|---|
| `openai_chat` | `wrap_model(recorder, native_create, *, instance_id, retention_policy=None, record_usage=False)` | `openai-chat` (`openai>=3.35.1`) |
| `anyllm_ollama` | `wrap_model(recorder, native_acompletion, *, instance_id, retention_policy=None)` | `anyllm-ollama` (`any-llm-sdk[ollama]>=1.29.0`, `ollama>=0.6.3`, `openai>=1.75.0`) |
| `mcp_client` | `wrap_mcp(recorder, native_client, *, client_id, server_key=None, retention_policy=None)` | `mcp` (`mcp>=2.3.0`, `mcp-types>=2.3.0`, `httpx2>=2.15.1`, `anyio>=4.0`) |
| `mcp_session` | `wrap_session(recorder, native_session, *, client_id, server_key=None, retention_policy=None)` | `mcp-session` (`mcp>=2.3.0`, `mcp-types>=2.3.0`, `httpx2>=2.15.1`, `anyio>=4.0`) |
| `mcp_session_legacy` | `wrap_session(...)`, same arguments | `mcp-session-legacy` (`mcp>=1.23.1,<2`, `httpx>=0.27`, `anyio>=4.0`) |

MCP 1.x and MCP 2.x cannot share an environment.

## Rules common to all adapters

- Scope is taken when the wrapped callable is invoked. The request is captured when the work actually runs; an un-awaited coroutine records nothing.
- Native return values, exceptions and cancellation are preserved. A capture failure is reported in receipts and losses, never raised in place of the native outcome.
- Wrong adapter arguments, an invalid evidence object or a reused evidence object fail before native work starts.
- Nothing is resolved from provider IDs, names or equal arguments. Attribution is explicit.

## Evidence objects

Pass a new object per call through `evidence=`.

- `ModelEvidence`: request receipt, response receipt, decisions (choice index, tool index, provider reference, receipt) and losses.
- `OperationEvidence`: start receipt, terminal receipt and losses. Shared by the three MCP adapters.
- Pass a decision's receipt to an MCP call with `decision=` to attribute the operation. A surrounding `rec.dispatch(...)` scope does the same from the host side. Without either the operation is unattributed.
- `annotations=` and `insertions=` on a model call are the [request annotations](capture.md#observations) of the core API.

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

- SDK arguments are forwarded unchanged. `extra_headers`, `extra_query` and `timeout` are not part of the recorded request. Legacy function forms or an overriding `extra_body` reach the SDK but prevent an authoritative request record.
- **Streams.** The returned proxy supports async iteration, context management and close. Chunks are forwarded as consumed; nothing is prefetched or drained. Early close, error and cancellation are recorded as distinct states.
- **Stream bounds.** 1,048,576 bytes of raw chunks and 1,048,576 bytes of pending tool fragments, at most 64 choices and 64 tool keys. Past a bound the aggregate is recorded as partial; native delivery continues.

### Usage counts

`record_usage=True` stores three provider-reported counts on the `model.response` event, whatever body retention is in effect. It is not forwarded to the provider.

| Recorded key | Native field |
|---|---|
| `prompt_tokens` | `usage.prompt_tokens` |
| `cached_tokens` | `usage.prompt_tokens_details.cached_tokens` |
| `cache_write_tokens` | `usage.prompt_tokens_details.cache_write_tokens` |

- Missing or invalid counts are `null`. An unset SDK default is not a reported zero.
- For streams, request the aggregate yourself and consume it: `stream_options={"include_usage": True}`. The aggregate chunk has empty `choices`.
- Counts are the provider's report, not a bill.

Read them from a closed recording (`RUN_ID` from `evidattice runs`; the second parameter is the last `sequence` seen, `-1` to start):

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

`read_fraction` is `NULL` when either count is unavailable, the prompt count is zero, or cached exceeds prompt.

## AnyLLM with Ollama

```python
from evidattice.integrations.anyllm_ollama import wrap_model

acompletion = wrap_model(recorder, provider.acompletion, instance_id="ollama-model")
```

Wrapped signature: `create(*native_args, evidence=None, annotations=None, insertions=(), **native_kwargs)`.

- `messages` must be a list. `timeout` and `session_label` are not model input.
- Recorded option keys: `num_keep`, `seed`, `num_predict`, `top_k`, `top_p`, `min_p`, `typical_p`, `repeat_last_n`, `temperature`, `repeat_penalty`, `presence_penalty`, `frequency_penalty`, `stop`, `num_ctx`, `num_batch`.
- Streams are wrapped for async iteration and `aclose` only.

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

- Each executed call writes one `mcp.request` and one `mcp.response`. Tool error, protocol error, timeout, transport error, cancellation and local error stay distinct.
- Only the wrapped public method is observed. SDK-internal retries, sampling, elicitation and progress notifications are not.
- An MCP 2 input-required result is recorded as incomplete, not as a final result.
- `resolution` stays `unknown` unless something was positively observed. A cache option is not proof of a cache hit.

## Retention callbacks

Every factory takes `retention_policy=None`: a synchronous `retention_policy(kind, payload, context)` that returns a [retention mapping](capture.md#retention). It receives detached copies; native arguments and results are never changed.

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

- Each body kind is decided separately: redacting a decision's arguments does not redact the same text in the response.
- A retained model request must keep `/messages` with the original message count, and `/tools` if it was submitted.
- Returning `None`, raising, or returning an invalid mapping stores no body, with policy `adapter_policy_error` and reason `retention_policy_failed`. The native call is unaffected.
- `capture="metadata"` omits bodies whatever the callback returns. Comparisons always use the original values.
- For streams the callback runs for each decision and for the final aggregate, not per chunk.
- `KeyboardInterrupt` and `SystemExit` raised inside a callback propagate.

## Host framework examples

Source examples for specific host seams; recheck them when you upgrade the framework.

| Example | What it attaches |
|---|---|
| `examples/fast_agent.py` | `make_recorded_llm_factory(recorder, model_spec, *, instance_prefix)` for fast-agent's `attach_llm`. A model-changing clone needs its own attachment. |
| `examples/fastmcp_session.py` | `attach_session(recorder, native_session, *, client_id, server_key=None)` on a FastMCP client's session. Reattach after reconnect. Cached high-level results bypass the session. |
| `examples/mcp_agent_session.py` | `make_session_init_hook(recorder, *, client_id, server_key=None)` for mcp-agent 0.2 (MCP 1.x environment). |
| `examples/pydantic_openai.py` | The OpenAI callable under Pydantic AI, with a mocked response. A per-run client clone needs its own attachment. |

A host path that bypasses the wrapped callable is not recorded. Declare that boundary unavailable or incomplete in `coverage`; do not count it as covered.
