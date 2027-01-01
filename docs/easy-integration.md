# Easy integration: `AgentRecorder`

`AgentRecorder` (lazily exported at top-level `from evidattice import AgentRecorder, IntegrationError`, and also importable from `evidattice.easy`) handles capture bookkeeping while your host owns requests, parsing, tool selection, retries, concurrency, client lifetimes, and stream consumption. See [Capture API](capture.md) for the core `Recorder` and [Integrations](integrations.md) for lower-level adapters.

## Handles

| Handle | Role |
|---|---|
| `AgentRecorder(path="evidattice.sqlite", ...)` | Recording destination and policy (defaults: `capture="content"`, `all_model_calls_recorded=True`, `mode="append"`). Construction is inert; `path=None` or `enabled=False` disables recording without creating files. Exposes `.path` and post-close `.run_id`. |
| `rec.conversation(name)` | History across turns (use separate conversations for concurrent turns; supports `with rec.conversation(name) as conv:`). |
| `conv.turn(prompt, *, conditions=None, ...)` | One application turn. Accepts optional `conditions`, `dataset_item_id`, and `repeat_index` ([Capture scopes](capture.md#scopes)). |
| `conv.model_call(payload, *, create=None, ...)` | Submitted JSON request. Call `call.done(response, tool_calls=...)` for manual payloads, or pass `create=` and invoke `call.create()`. After completion, `call.tool_calls` returns assembled `ModelDecision` entries. |
| `call.choice(tc)` / `call.choice(name, args, *, tool_call_id=None)` | Host-selected tool call from the response: 1-arg SDK/decision object (backfilling streaming delta args automatically) or 2-arg name + arguments with optional `tool_call_id=`. |
| `choice.run(local=False)` -> `attempt` | One actual tool invocation (use `local=True` with `attempt.call` / `attempt.acall`). |
| `choice.refuse()` / `choice.defer()` | Record an explicit `refuse` or `defer` `host.dispatch` for a model decision inside its originating live turn (satisfies `decision_accountability` without executing the tool). Optionally pass a reply string (for example `choice.refuse("Policy blocked")`) or tool-message dict to format and bind a tool reply message. |
| `attempt.answer(message, *, prepared=False, key=...)` | Binds the submitted tool message to this invocation and returns it unchanged. |
| `attempt.answer_mcp(result, *, tool_call_id=None, transform=None, key=...)` | Zero-SDK duck-typed helper: formats a complete MCP result with nonempty text-only content blocks (including MCP 2.x results that also carry `structured_content` / `structuredContent`) into an OpenAI tool message, binds it (setting `prepared=True` when `transform=` is supplied), and returns the message. |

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

- **Destination and modes.** Defaults to `"evidattice.sqlite"`. An existing directory or trailing-`/` path resolves to `<dir>/evidattice.sqlite` at `start()` and sets `rec.path`. `AgentRecorder(None)` and `enabled=False` create no files (`rec.run_id` stays `None`). Verified Evidattice files append by default (`mode="exclusive"` raises `FileExistsError`; `mode="overwrite"` resets in place; foreign files and symlinks are always refused untouched).
- **Post-close `rec.run_id`.** Retained after `close()` / `aclose()`, so `assert_evidence(rec)` verifies the exact run produced by this recorder even when appending into a shared `.sqlite` file.
- **Capture and coverage.** Defaults are `capture="content"` (pass `capture="metadata"` or `retention_policy` to omit/redact bodies) and `all_model_calls_recorded=True` (set `False` when capturing only part of model traffic).
- **Close and finalize.** Check `closed.writer_stopped`, `closed.portable`, `closed.run_close_state`, and `closed.reason`. If a file is not yet portable after close, release external readers and call `rec.finalize(timeout=5.0)`.
- **Processes and context managers.** Start one recorder per process (never share across `fork`). `with AgentRecorder(...) as rec:` starts and closes cleanly; `rec` never closes your native SDK clients.

## Model calls and MCP tools

Inside an async host's turn loop, wrap your initialized MCP client or session with `rec.mcp(...)` (which auto-detects MCP 2 `Client`, MCP 2 `ClientSession`, or MCP 1.x `ClientSession`, or accepts explicit `kind="client" | "session" | "session_legacy"`):

```python
tools = rec.mcp(native_session, name="tools", kind="session")

with conv.turn(user_input, conditions={"route": "tools"}):
    payload = {"messages": messages, "tools": tool_definitions}
    with conv.model_call(payload) as call:
        response = await request_json(payload)
        call.done(response)

    name, arguments = parse_selected_tool(response)
    choice = call.choice(name, arguments)
    with choice.run() as attempt:
        result = await tools.call_tool(name, arguments)
    messages.append(make_assistant_message(response))
    messages.append(attempt.answer_mcp(result, tool_call_id=tool_call_id))

    with conv.model_call(payload) as followup:
        final_response = await request_json(payload)
        followup.done(final_response)
```

- **Decision-aware gate:** Direct Q&A turns with 0 tool calls pass `gate` via `model_responses >= 1` (and auto-profile omits `easy.mcp` when no MCP activity occurred). Once a model emits a tool decision, every non-refused/non-deferred decision must be answered in a later model request (`decision_accountability` + `answer_occurrences >= 1`); stopping after appending the tool message fails `gate`.
- **`attempt.answer_mcp` and `choice.answer_mcp`:** Accept any duck-typed MCP result (dict or SDK object) containing complete, nonempty text-only content blocks — including MCP 2.x results that also populate `structured_content` / `structuredContent` (missing, empty, or non-text content blocks raise `ValueError`). A single text block formats as `str`; multiple blocks format as `[{"type": "text", "text": ...}]`. `tool_call_id` defaults to the selected decision's `provider_ref`; passing `transform=lambda texts: ...` declares `prepared=True`.
- One `choice.run()` wraps one invocation; `choice.answer(...)` / `choice.answer_mcp(...)` are shorthand when there was exactly one attempt.

## Native OpenAI Chat

Requires `evidattice[openai-chat]==0.6.0` (or `evidattice[anyllm-ollama]==0.6.0` for `any-llm` with Ollama). Both **sync and async** `create=` callables work for OpenAI Chat and `any-llm` (sync `any-llm` sanitizes `session_label` and `timeout` without requiring `openai.Stream`). Passing `create=` requires calling `call.create()` inside the `with` block (omitting it notes `model_create_missing` and raises `IntegrationError` when `strict=True`).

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

- **Streaming tool calls:** Pass `"stream": True` in `payload`, consume the stream from `await call.create()` (or `call.create()` for sync clients) yourself, and close it. Evidattice never prefetches or drains streams. Once consumed, `call.tool_calls` exposes assembled `ModelDecision` objects with `.name`, `.arguments_raw`, `.arguments`, `.id`, `.provider_ref`, `.choice_index`, `.tool_index`, and `.receipt`.
- **1-arg delta backfill:** Passing a partial streaming SDK tool-call delta to `call.choice(delta)` automatically backfills missing arguments from the assembled `ModelDecision`, preventing false `forwarded_change` flags.
- **`record_usage=True`** records `prompt_tokens`, `cached_tokens`, and `cache_write_tokens` on `model.response` when reported by the provider.

## Rebuilt history and prepared messages

In-memory history matches by object identity. Additionally, `attempt.answer(message)` on a dict with a valid `"tool_call_id"` indexes that `tool_call_id` for the conversation, so shallow copies (`dict(msg)`) or rebuilt dicts preserving `"tool_call_id"` correlate automatically while verifying `submitted_text_digest` and flagging duplicate collisions as `binding_conflict`.

For custom keys or messages without `tool_call_id`, bind an explicit key and pass `message_keys=`:

```python
messages.append(attempt.answer(tool_message, key="tool-answer-17", prepared=True))
message_keys.append("tool-answer-17")

with conv.model_call({"messages": messages}, message_keys=message_keys) as call:
    ...
```

- `message_keys` has one entry per message (`None` means object identity).
- `rec.conversation(..., key=fn)` derives keys for tool messages; non-tool messages returning `None` are left undisturbed.
- `prepared=True` (or `answer_mcp(..., transform=...)`) snapshots the transformed text so `gate` validates the declared preparation while preserving raw `text_equal: false`.
- Pass `is_tool_message=predicate` if your host uses a role other than `"tool"`.

## Retries, parallel calls, local tools

- **Retries:** Wrap each inner invocation in its own `with choice.run() as attempt` and bind only the attempt you actually submit.
- **Parallel calls:** Give each concurrent task its own `choice.run()`; never share an `attempt`.
- **Local tools:** Use `choice.run(local=True)` with `attempt.call` or `await attempt.acall`:

  ```python
  with choice.run(local=True) as attempt:
      result = attempt.call(local_function, **arguments)   # or: await attempt.acall(...)
  messages.append(attempt.answer({"role": "tool", "tool_call_id": "call-1", "content": result}))
  ```

  When `attempt.call` / `attempt.acall` returns text (`str` or text-block list), `AgentRecorder` captures its text projection so `evidattice gate` verifies the submitted local answer directly (PASS when faithful, FAIL when mutated). When `attempt.call` / `attempt.acall` returns a non-text JSON value (such as a `dict` or `list`), pass `prepared=True` on `attempt.answer(...)` (for example with `json.dumps(result)`) so `gate` verifies the declared preparation (PASS when faithful, FAIL if altered); un-prepared non-text local results stay `UNKNOWN` unless `gate --answers mcp` (`allow_local_tools=True`) is used alongside at least one MCP answer.
- **Refusals and deferrals:** When a host declines or defers a model tool decision inside its originating live turn instead of running it, call `choice.refuse()` or `choice.defer()`. Both record a linked `host.dispatch` (`action="refuse"` / `"defer"`) that satisfies `decision_accountability` in `gate` without requiring a tool answer. When the provider requires a tool reply message before continuing (such as OpenAI Chat), pass a string or tool-message dict directly — for example `messages.append(choice.refuse("Policy blocked"))` (or call `choice.answer(msg)` after `choice.refuse()`) — to record the linked `host.dispatch` plus `host.tool_result` and bind the reply cleanly.
- **Host-initiated work:** Use `conv.host_call(name, arguments)` inside a turn, then `run()`, for operations with no model decision.

## Limits and diagnostics

- `limits`, `capture`, `comparisons`, and `environment` pass through to core `Recorder` ([Capture API](capture.md)).
- `retention_policy(kind, payload, context)` is evaluated by `AgentRecorder` and its wrapped model/MCP adapters (not passed directly to core `Recorder`). It must be a synchronous callable receiving detached copies of `(kind, payload, context)` and returning an explicit retention dict (never `None`):
  - Retain or replace: `{"policy_id": "...", "retained": payload_or_replacement, "redacted": False, "truncated": False}` (for `model.request`, `"retained"` must preserve `/messages` with the original message count and `/tools` if submitted).
  - Omit: `{"policy_id": "...", "omitted_reason": "..."}` (cannot combine `"retained"` and `"omitted_reason"`).
  - Invalid returns or exceptions omit the body with `policy_id="adapter_policy_error"`, `omitted_reason="retention_policy_failed"` and record `retention_unavailable` in `rec.diagnostics`. Callbacks apply to model, MCP, and host-result payloads; use `capture="metadata"` to omit turn prompts and dispatch arguments ([Capture retention](capture.md#retention), [Retention callbacks](integrations.md#retention-callbacks)).
- Per conversation: `binding_limit=1024`, `key_byte_limit=256`, `prepared_byte_limit=1048576`.
- `rec.diagnostics` lists `reason`, `hint`, and `count`; `rec.health()` reports queue and storage state. `strict=True` raises `IntegrationError` on wiring mistakes only — storage or capacity loss never interrupts the host.

| Symptom | Action |
|---|---|
| `model_create_missing` | Call `call.create()` inside `with conv.model_call(..., create=...)` |
| Unknown binding after rebuilding history | Preserve `tool_call_id` or pass matching `message_keys` |
| Ambiguous retry or fan-out | One invocation per `choice.run()`; bind the selected attempt |
| Binding conflict or limit | Use distinct keys / `tool_call_id`s; close finished conversations |
| Prepared content unavailable | Use `str` or text-block list content within `prepared_byte_limit` |
| Writer or storage failure | Close, fix storage, start a new recorder on a clean path |

## Complete SDK-free host example

Run in an empty directory (or reuse an existing verified file to append another run):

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

The second turn submits shallow copies auto-correlated via `tool_call_id`, so both `assert_evidence(rec)` and `evidattice gate run.sqlite --text` return **PASS** (exit `0`). Omitting the second turn fails `decision_accountability` and `minimum_activity` (exit `2`). See [Examples](examples.md) for `examples/openai_mcp.py` and [Agent setup](agent-setup.md) for streaming and multi-tool recipes.
