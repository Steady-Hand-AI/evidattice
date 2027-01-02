# Easy integration: `AgentRecorder`

`AgentRecorder` (lazily exported at `from evidattice import AgentRecorder, IntegrationError`, also in `evidattice.easy`) handles capture bookkeeping while your host owns requests, parsing, tool selection, retries, concurrency, client lifetimes, and stream consumption. For pure-Python non-LLM workflows, use [`BehaviorRecorder`](agent-guide.md#record-typed-behavior-facts); see [Capture API](capture.md) for core `Recorder` and [Integrations](integrations.md) for lower-level adapters.

## Handles

| Handle | Role |
|---|---|
| `AgentRecorder(path="evidattice.sqlite", ...)` | Recording destination and policy ([Start and close](#start-and-close)); exposes `.path` and `.run_id`. |
| `rec.conversation(name)` | History across turns (separate conversations for concurrent turns; supports `with`). |
| `conv.turn(prompt, *, conditions=None, ...)` | One turn; optional `conditions`, `dataset_item_id`, `repeat_index` ([Capture scopes](capture.md#scopes)). |
| `conv.model_call(payload, *, create=None, ...)` | Submitted request. Call `call.done(response, tool_calls=...)` or pass `create=` and call `call.create()`. Exposes `call.tool_calls`. |
| `call.choice(tc)` / `call.choice(name, args, *, tool_call_id=None)` | Selected tool call: 1-arg decision/SDK object (backfills streaming delta args) or 2-arg name + args. |
| `choice.run(local=False)` -> `attempt` | One invocation (`local=True` for `attempt.call` / `attempt.acall`). |
| `choice.refuse()` / `choice.defer()` | Records `refuse`/`defer` `host.dispatch` in the live turn (optional reply string or dict binds a tool reply). |
| `attempt.answer(message, *, prepared=False, key=...)` | Binds the submitted tool message and returns it unchanged. |
| `attempt.answer_mcp(result, *, tool_call_id=None, transform=None, key=...)` | Zero-SDK helper: formats nonempty text-only MCP results (including MCP 2.x `structured_content`) into an OpenAI tool message and binds it. |

## Start and close

```python
from evidattice import AgentRecorder, assert_evidence

rec = AgentRecorder("recordings/", strict=True)
rec.start()                         # in the worker that uses it
with rec.conversation("chat-123") as conv:
    ...                             # turn loop, see below
closed = rec.close()                # async hosts: await rec.aclose()
assert closed and closed.writer_stopped and closed.portable
assert_evidence(rec)                # binds strictly to (rec.path, rec.run_id)
```

- **Destination and modes:** Defaults to `path="evidattice.sqlite"`, `capture="content"` (`capture="metadata"` or `retention_policy` omits/redacts bodies), `all_model_calls_recorded=True`, and `mode="append"`. Construction is inert; `AgentRecorder(None)` and `enabled=False` create no files (`rec.run_id` stays `None`). Directories resolve to `<dir>/evidattice.sqlite` at `start()`. `mode="exclusive"` raises `FileExistsError`; `mode="overwrite"` resets a verified file in place; foreign files and symlinks are refused untouched.
- **Post-close `rec.run_id` and lifecycle:** `rec.run_id` stays readable after `close()`/`aclose()`, binding `assert_evidence(rec)` to this run even in shared append files. Check `closed.writer_stopped`, `closed.portable`, `closed.run_close_state`, and `closed.reason` (retry via `rec.finalize(timeout=5.0)`). Start one recorder per process (never across `fork`). `with AgentRecorder(...) as rec:` closes cleanly without closing SDK clients.

## Model calls and MCP tools

Wrap an initialized MCP client or session with `rec.mcp(...)` (auto-detecting MCP 2 `Client`, MCP 2 `ClientSession`, or MCP 1.x `ClientSession`, or pass explicit `kind="client" | "session" | "session_legacy"`):

```python
tools = rec.mcp(native_session, name="tools", kind="session")

with conv.turn(user_input, conditions={"route": "tools"}):
    payload = {"messages": messages, "tools": tool_definitions}
    with conv.model_call(payload) as call:
        response = await request_json(payload)
        call.done(response)

    for tc in call.tool_calls:
        choice = call.choice(tc)
        with choice.run() as attempt:
            result = await tools.call_tool(tc.name, tc.arguments)
        messages.append(attempt.answer_mcp(result))

    with conv.model_call(payload) as followup:
        final_response = await request_json(payload)
        followup.done(final_response)
```

- **Manual `call.done(response, tool_calls=...)`:** Automatically extracts structured `response["tool_calls"]` and OpenAI `choices[*].message.tool_calls` (or an explicit `tool_calls=[...]` list) into `model.tool_call` events and exposes them on `call.tool_calls` for `decision_accountability`. Matching `call.choice(tc)` reuses those recorded decisions without duplicating them.
- **Decision-aware gate:** Direct Q&A turns (0 tool calls) pass `gate` via `model_responses >= 1` (omitting `easy.mcp` when unused). When a model emits tool decisions, every non-refused/non-deferred decision must be answered in a later model request (`decision_accountability` + `answer_occurrences >= 1`).
- **`attempt.answer_mcp` / `choice.answer_mcp`:** Accept any duck-typed MCP result (dict or SDK object) with complete, nonempty text-only content blocks — including MCP 2.x results that also populate `structured_content` / `structuredContent` (missing, empty, or non-text blocks raise `ValueError`). One text block formats as `str`; multiple blocks format as `[{"type": "text", "text": ...}]`. `tool_call_id` defaults to the selected decision's `provider_ref`; `transform=lambda texts: ...` sets `prepared=True`.
- One `choice.run()` wraps one invocation; `choice.answer(...)` / `choice.answer_mcp(...)` are shorthand for a single attempt.

## Native OpenAI Chat

Requires `evidattice[openai-chat]==0.6.0` (or `evidattice[anyllm-ollama]==0.6.0` for `any-llm` with Ollama). Both **sync and async** `create=` callables work for OpenAI Chat and `any-llm` (sync `any-llm` sanitizes `session_label` and `timeout` without requiring `openai.Stream`). Passing `create=` requires calling `call.create()` inside the `with` block (omitting it notes `model_create_missing` and raises `IntegrationError` under `strict=True`).

```python
with conv.model_call(payload, create=client.chat.completions.create, record_usage=True) as call:
    response = await call.create()      # sync clients: response = call.create()

if call.tool_calls:                     # works identically for normal and streaming calls
    messages.append({
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": tc.id, "type": "function",
             "function": {"name": tc.name, "arguments": tc.arguments_raw or "{}"}}
            for tc in call.tool_calls
        ],
    })
    for tc in call.tool_calls:
        choice = call.choice(tc)        # or call.choice(sdk_tool_call) / call.choice(name, args, tool_call_id=tc.id)
        with choice.run() as attempt:
            result = await tools.call_tool(
                tc.name, tc.arguments if isinstance(tc.arguments, dict) else {}
            )
        messages.append(attempt.answer_mcp(result))
```

- **Streaming tool calls:** Pass `"stream": True`, consume the stream from `await call.create()` (or `call.create()`) yourself, and close it. Evidattice never prefetches or drains streams. Once consumed, `call.tool_calls` exposes assembled `ModelDecision` entries (`.name`, `.arguments_raw`, `.arguments`, `.id`, `.provider_ref`, `.choice_index`, `.tool_index`, `.receipt`).
- **1-arg delta backfill:** Passing a partial streaming SDK tool-call delta to `call.choice(delta)` backfills missing arguments from the assembled `ModelDecision`, avoiding false `forwarded_change` flags.
- **`record_usage=True`** records `prompt_tokens`, `cached_tokens`, and `cache_write_tokens` on `model.response` when reported.

## Rebuilt history and prepared messages

In-memory history matches by object identity. `attempt.answer(message)` on a dict with a valid `"tool_call_id"` also indexes that ID for the conversation, so shallow copies (`dict(msg)`) correlate automatically while verifying `submitted_text_digest` and flagging duplicate collisions as `binding_conflict`.

For custom keys or messages without `tool_call_id`, bind an explicit key and pass `message_keys=`:

```python
messages.append(attempt.answer(tool_message, key="tool-answer-17", prepared=True))
message_keys.append("tool-answer-17")

with conv.model_call({"messages": messages}, message_keys=message_keys) as call:
    ...
```

- `message_keys` has one entry per message (`None` uses object identity). `rec.conversation(..., key=fn)` derives keys for tool messages while leaving non-tool messages returning `None` undisturbed.
- `prepared=True` (or `answer_mcp(..., transform=...)`) snapshots the transformed text so `gate` validates the declared preparation while preserving raw `text_equal: false`.
- Pass `is_tool_message=predicate` if your host uses a role other than `"tool"`.

## Retries, parallel calls, local tools

- **Retries & parallel calls:** Give each retry or concurrent task its own `with choice.run() as attempt:`; bind only the submitted attempt and never share an `attempt`.
- **Local tools:** Use `choice.run(local=True)` with `attempt.call` or `await attempt.acall`:

  ```python
  with choice.run(local=True) as attempt:
      result = attempt.call(local_function, **arguments)   # or: await attempt.acall(...)
  messages.append(attempt.answer({"role": "tool", "tool_call_id": "call-1", "content": result}))
  ```

  Text results (`str` or text-block lists) compare directly in `evidattice gate` (PASS when faithful, FAIL when mutated). For structured non-text results, `attempt.call` / `attempt.acall` normalizes dataclasses and Pydantic models (`model_dump`) alongside `dict` and `list`; serialize the value and pass `prepared=True` on `attempt.answer(...)` (for example `json.dumps(result)`) so `gate` verifies the declared preparation (PASS when faithful, FAIL if altered). Un-prepared non-text local results stay `UNKNOWN` unless `--answers mcp` (`allow_local_tools=True`) is set alongside at least one MCP answer.
- **Refusals and deferrals:** Call `choice.refuse()` or `choice.defer()` inside the originating live turn to record a linked `host.dispatch` (`action="refuse"` / `"defer"`) that satisfies `decision_accountability`. When the provider requires a tool reply before continuing, pass a string or tool-message dict directly — e.g. `messages.append(choice.refuse("Policy blocked"))` (or call `choice.answer(msg)` after `choice.refuse()`) — to record the linked `host.dispatch` + `host.tool_result` and bind the reply.
- **Host-initiated work:** Use `conv.host_call(name, arguments)` inside a turn, then `run()`, for operations without a model decision.

## Limits and diagnostics

- `limits`, `capture`, `comparisons`, and `environment` forward to core `Recorder` ([Capture API](capture.md)).
- `retention_policy(kind, payload, context)` runs synchronously inside `AgentRecorder` and its wrapped adapters on detached copies, returning an explicit dict (never `None`):
  - Retain/replace: `{"policy_id": "...", "retained": payload_or_replacement, "redacted": False, "truncated": False}` (`model.request` replacements must preserve `/messages` count and `/tools` if submitted).
  - Omit: `{"policy_id": "...", "omitted_reason": "..."}` (mutually exclusive with `"retained"`).
  - Invalid returns or exceptions omit with `policy_id="adapter_policy_error"`, `omitted_reason="retention_policy_failed"`, noting `retention_unavailable` in `rec.diagnostics`. Use `capture="metadata"` to omit turn prompts and dispatch arguments ([Capture retention](capture.md#retention), [Retention callbacks](integrations.md#retention-callbacks)).
- Per conversation: `binding_limit=1024`, `key_byte_limit=256`, `prepared_byte_limit=1048576`.
- `rec.diagnostics` lists `reason`, `hint`, and `count`; `rec.health()` reports queue and storage state. `strict=True` raises `IntegrationError` on wiring mistakes only — storage loss never interrupts the host.

| Symptom | Action |
|---|---|
| `model_create_missing` | Call `call.create()` inside `with conv.model_call(..., create=...)` |
| Unknown binding after rebuilding history | Preserve `tool_call_id` or pass matching `message_keys` |
| Ambiguous retry or fan-out | One invocation per `choice.run()`; bind the selected attempt |
| Binding conflict or limit | Use distinct keys / `tool_call_id`s; close finished conversations |
| Prepared content unavailable | Use `str` or text-block list content within `prepared_byte_limit` |
| Writer or storage failure | Close, fix storage, start a new recorder on a clean path |

## Complete SDK-free host example

Run in an empty directory (or append to an existing verified file):

```sh
env_dir=$(mktemp -d)
python3 -m venv "$env_dir"
. "$env_dir/bin/activate"
python -m pip install evidattice==0.6.0
python - run.sqlite <<'PYTHON'
import sys
from evidattice import AgentRecorder, assert_evidence

messages = [{"role": "user", "content": "Echo alpha"}]
with AgentRecorder(sys.argv[1], strict=True) as rec:
    with rec.conversation("demo") as conv:
        with conv.turn("Echo alpha", conditions={"variant": "local"}):
            with conv.model_call({"messages": messages}) as call:
                response = {"name": "echo", "arguments": {"text": "alpha"}}
                call.done(response)
            choice = call.choice(response["name"], response["arguments"])
            with choice.run(local=True) as attempt:
                result = attempt.call(lambda text: text, **response["arguments"])
            messages.append(attempt.answer({"role": "tool", "tool_call_id": "call-1", "content": result}))
        with conv.turn("Continue"):
            with conv.model_call({"messages": [dict(m) for m in messages]}) as call:
                call.done({"content": result})

assert_evidence(rec)
PYTHON
evidattice gate run.sqlite --text
evidattice doctor run.sqlite
evidattice explain run.sqlite --last --text
```

The second turn submits shallow copies auto-correlated via `tool_call_id`, so `assert_evidence(rec)` and `evidattice gate run.sqlite --text` both return **PASS** (exit `0`). Omitting the second turn fails `decision_accountability` and `minimum_activity` (exit `2`). See [Examples](examples.md) and [Agent setup](agent-setup.md) for streaming and multi-tool recipes.
