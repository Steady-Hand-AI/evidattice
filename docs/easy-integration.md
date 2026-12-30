# Easy integration: `AgentRecorder`

`evidattice.easy.AgentRecorder` does the capture bookkeeping. Your host keeps its model requests, parsing, tool selection, retries, concurrency, client lifetimes and stream consumption. You never build receipts, IDs or JSON pointers yourself. The core API is in [Capture](capture.md); SDK adapters are in [Integrations](integrations.md).

## Handles

| Handle | What the host states |
|---|---|
| `AgentRecorder(path="evidattice.sqlite", ...)` | Where and how to record (defaults: `capture="content"`, `all_model_calls_recorded=True`). Construction does nothing; `path=None` or `enabled=False` disables recording without creating files. |
| `rec.conversation(name)` | One history across successive turns. Use separate conversations for concurrent turns. |
| `conversation.turn(prompt)` | The lifetime of one application turn. Optional `dataset_item_id` and `repeat_index` keyword arguments follow the [capture API](capture.md#scopes). |
| `conversation.model_call(payload)` | The JSON the host submits. `call.done(response)` records the response, or pass `create=` and invoke `call.create()`. |
| `call.choice(tool_call)` / `call.choice(name, arguments)` | The tool call the host selected from the response (1-argument SDK tool call or explicit name and arguments). |
| `choice.run()` → `attempt` | One actual invocation, even if its capture is rejected. |
| `attempt.answer(message)` | This invocation produced this submitted message. Returns the message unchanged. |

## Start and close

```python
from evidattice.easy import AgentRecorder

rec = AgentRecorder("recordings/", strict=True)
rec.start()                         # in the worker that uses it
conversation = rec.conversation("chat-123")
try:
    ...                             # the turn loop, see below
finally:
    conversation.close()
    closed = rec.close()            # async hosts: await rec.aclose()
```

- **Destination.** Defaults to `"evidattice.sqlite"` (`AgentRecorder()`). An existing directory or a path ending in `/` resolves to `<dir>/evidattice.sqlite` at `start()` and exposes it as `rec.path`. `AgentRecorder(None)` and `enabled=False` disable recording without creating files. Existing verified Evidattice recordings append by default (`mode="append"`); use `mode="exclusive"` to raise `FileExistsError` on collision or `mode="overwrite"` to reset a verified recording in place. Non-Evidattice files and symlinks are always refused untouched with `FileExistsError`.
- **Capture.** The default `capture="content"` retains bodies. Pass `capture="metadata"` (or a `retention_policy` callback) to omit or redact bodies.
- **Model coverage.** `all_model_calls_recorded=True` is the default. Set `all_model_calls_recorded=False` when your host captures only part of its model calls (which leaves model coverage unknown in `gate`). Strict mode checks wiring independently.
- **Close result.** Check `closed.writer_stopped`, `closed.portable`, `closed.run_close_state` and `closed.reason`. A portable file is not proof of complete capture. Disabled recording returns `None`.
- **Not portable after close.** Release whatever blocks the file (for example an external reader), then call `rec.finalize(timeout=5.0)`.
- **Processes.** Do not use a recorder inherited through fork. Start one recorder per worker, each with its own path.
- **Wiring.** Call `rec.start()` and wrap each model call in `conversation.turn(...)` to enable capture. The host can still run when either step is missing. Use `strict=True` while integrating and consult [limits and diagnostics](#limits-and-diagnostics) for capture failures.
- `with AgentRecorder(...) as rec` starts and closes too. The recorder never closes your native clients.

## Model calls and MCP tools

Use this fragment inside your async host’s turn loop. Supply the initialized MCP session, message history, tool definitions, model request, parsing and formatting functions. Include the assistant’s tool choice in the format your provider expects.

```python
tools = rec.mcp(native_session, name="tools", kind="session")   # kind="client" for the MCP client

with conversation.turn(user_input):
    payload = {"messages": messages, "tools": tool_definitions}
    with conversation.model_call(payload) as call:
        response = await request_json(payload)
        call.done(response)

    name, arguments = parse_selected_tool(response)
    choice = call.choice(name, arguments)
    with choice.run() as attempt:
        result = await tools.call_tool(name, arguments)
    messages.append(make_assistant_message(response))
    messages.append(attempt.answer(make_tool_message(result)))

    with conversation.model_call(payload) as followup:
        final_response = await request_json(payload)
        followup.done(final_response)
```

`attempt.answer` binds the message to the tool invocation. The second request submits the updated `payload["messages"]`. Stopping after the append can give FAIL because the default gate requires at least one submitted answer.

- The wrapper exposes `list_tools` and `call_tool`. Your host initializes and closes the session.
- One `choice.run()` wraps exactly one invocation. `choice.answer(message)` is shorthand when there was exactly one.
- This manual path takes ordinary JSON values. It does not serialize SDK objects and does not record streaming.

## Native OpenAI Chat

Needs the `openai-chat` extra (or `anyllm-ollama` for `any-llm` with Ollama). Both **sync and async** `create=` callables are supported; passing `create=` requires calling `call.create()` inside the `with` block (leaving it uncalled triggers `IntegrationError` in `strict=True`).

```python
with conversation.model_call(payload, create=client.chat.completions.create) as call:
    response = await call.create()      # sync clients: response = call.create()
selected = response.choices[host_choice_position].message.tool_calls[host_tool_position]
choice = call.choice(selected)          # or pass choice_index= and tool_index= to disambiguate duplicate IDs
```

Selection stays in your host. `record_usage=True` records the provider's usage counts when present.

**Streams.** Pass `stream=True`, consume the stream returned by `await call.create()` (or `call.create()` for sync clients) yourself and close it. Nothing is prefetched or drained for you.

## Rebuilt history and prepared messages

In-memory history is matched by object identity. In addition, calling `attempt.answer(message)` on a dict containing a valid `"tool_call_id"` automatically indexes that `tool_call_id` for this conversation, so shallow copies (such as `dict(msg)` or rebuilt dicts preserving `"tool_call_id"`) bind automatically without manual `message_keys` while still verifying `submitted_text_digest` and flagging conflicting duplicate `tool_call_id` bindings as `binding_conflict`. For messages without `tool_call_id` or custom storage keys, bind an explicit key and pass the keys beside the messages:

```python
messages.append(attempt.answer(tool_message, key="tool-answer-17", prepared=True))
message_keys.append("tool-answer-17")

with conversation.model_call({"messages": messages}, message_keys=message_keys) as call:
    ...
```

- `message_keys` has one entry per message; `None` means identity. A key that is not found stays unknown.
- `conversation(..., key=function)` derives keys for tool messages; non-tool messages returning `None` are left undisturbed, while a tool message returning `None` is unresolved.
- `prepared=True` declares that the host changed the tool result before sending it and snapshots supported text at bind time. The raw mismatch stays visible.
- A `role="tool"` message without a binding is unknown. If your host sends tool answers under another role, pass `is_tool_message=predicate` to `conversation(...)`.

## Retries, parallel calls, local tools

- **Retries.** Put `with choice.run() as attempt` around the inner invocation and bind the attempt you actually used. A rejected attempt never borrows an earlier one. Do not retry because capture failed.
- **Parallel.** Each task owns its own `choice.run()`. Do not share an attempt.
- **Local tool.** State it explicitly:

  ```python
  with choice.run(local=True) as attempt:
      result = attempt.call(local_function, **arguments)   # or: await attempt.acall(...)
  messages.append(attempt.answer({"role": "tool", "content": str(result)}))
  ```

  Submit the updated history in the next model call as [above](#model-calls-and-mcp-tools). When `attempt.call` or `attempt.acall` returns text (`str` or text-block list), `AgentRecorder` captures its text projection so `evidattice gate` compares the submitted local answer directly (PASS when faithful, FAIL when mutated). Non-text local results stay unknown unless `gate --answers mcp` is used alongside at least one MCP answer.
- **Host-initiated work.** `conversation.host_call(name, arguments)` inside a turn, then `run()` as above. It gets no model decision.

## Limits and diagnostics

- `limits`, `capture`, `comparisons`, `environment` and `retention_policy` pass through to the core ([Capture](capture.md)).
- A retention callback applies to model, MCP and host-result payloads. Turn prompts and dispatch arguments are not redacted by it; use `capture="metadata"` to omit bodies.
- Per conversation: `binding_limit=1024` entries, `key_byte_limit=256` bytes per key, `prepared_byte_limit=1048576` bytes. Overflow refuses the new binding and leaves attribution unknown.
- `rec.diagnostics` lists `reason`, `hint` and `count`; `rec.health()` reports capture and storage state. The first note per reason is logged at `WARNING` on `evidattice.easy`.
- `strict=True` raises `IntegrationError` for wiring mistakes only. Capacity or storage loss never stops the host, in either mode.

| Symptom | Action |
|---|---|
| Unknown binding after rebuilding history | Pass the same message keys |
| Ambiguous retry or fan-out | One invocation per `choice.run()`; bind the selected attempt |
| Binding conflict or limit | Use distinct keys; close finished conversations |
| Prepared content unavailable | Use plain text content; check the size limit |
| Rejected capture | Read `rec.health()`; the native result is unaffected |
| Writer or storage failure | Close, fix storage, start a new recorder on a new path |

## Complete SDK-free host example

Run in a directory where `run.sqlite` does not yet exist (or reuse an existing verified file to append another run).

```sh
env_dir=$(mktemp -d)
python3 -m venv "$env_dir"
. "$env_dir/bin/activate"
python -m pip install evidattice==0.5.28
python - run.sqlite <<'PYTHON'
import sys
from evidattice.easy import AgentRecorder

messages = [{"role": "user", "content": "Echo alpha"}]
rec = AgentRecorder(sys.argv[1], strict=True)
rec.start()
conversation = rec.conversation("demo")
try:
    with conversation.turn("Echo alpha"):
        with conversation.model_call({"messages": messages}) as call:
            response = {"name": "echo", "arguments": {"text": "alpha"}}
            call.done(response)
        choice = call.choice(response["name"], response["arguments"])
        with choice.run(local=True) as attempt:
            result = attempt.call(lambda text: text, **response["arguments"])
        messages.append(attempt.answer({"role": "tool", "tool_call_id": "call-1", "content": result}))
    with conversation.turn("Continue"):
        with conversation.model_call({"messages": [dict(m) for m in messages]}) as call:
            call.done({"content": result})
finally:
    conversation.close()
    closed = rec.close()
assert closed.writer_stopped and closed.portable, closed
PYTHON
evidattice gate run.sqlite --text
evidattice doctor run.sqlite
evidattice explain run.sqlite --last --text
```

The second turn submits copies of the messages (auto-correlated via `tool_call_id`) with the local text result `"alpha"`, so `evidattice gate run.sqlite --text` returns **PASS** (exit 0). Omitting the second turn gives FAIL because no answer was submitted. See [Examples](examples.md) for `examples/openai_mcp.py`, which uses real SDK clients with local peers.
