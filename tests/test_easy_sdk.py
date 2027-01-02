"""Facade contracts through genuine SDKs and deterministic in-process peers."""
import asyncio
from contextlib import closing
from functools import wraps
import json
import sqlite3

import httpx2
from mcp import Client
from mcp.server import Server
import mcp_types
from openai import AsyncOpenAI
import pytest

from evidattice import Recorder
from evidattice._types import CaptureResult
from evidattice.easy import AgentRecorder, IntegrationError


def tool(label):
    return {"id": "call_" + label, "type": "function", "function": {
        "name": "echo", "arguments": json.dumps({"text": label})}}


ASSISTANT = {"role": "assistant", "content": None, "tool_calls": [tool("alpha"), tool("beta")]}
SINGLE_COMPLETION = {"id": "completion-single", "object": "chat.completion", "created": 0,
                     "model": "fixture-model", "choices": [
                         {"index": 0, "message": {"role": "assistant", "content": None,
                          "tool_calls": [tool("alpha")]}, "finish_reason": "tool_calls"}]}
COMPLETION = {"id": "completion", "object": "chat.completion", "created": 0,
              "model": "fixture-model", "choices": [
                  {"index": 0, "message": ASSISTANT, "finish_reason": "tool_calls"},
                  {"index": 1, "message": {"role": "assistant", "content": None,
                   "tool_calls": [tool("unselected")]}, "finish_reason": "tool_calls"}]}


def persisted(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        events = [dict(row) for row in db.execute("SELECT * FROM events ORDER BY sequence")]
        links = [dict(row) for row in db.execute("SELECT * FROM links")]
    for event in events:
        event["details"] = json.loads(event["details_json"])
    return events, links


async def parallel_host(path):
    """The host chooses native completion positions and passes explicit attempts."""
    observed = {"requests": [], "tools": [], "returns": []}
    entered = {label: asyncio.Event() for label in ("alpha", "beta")}
    release = {label: asyncio.Event() for label in ("alpha", "beta")}
    alpha_count = 0

    async def provider(request):
        observed["requests"].append(request.content)
        return httpx2.Response(200, json=COMPLETION)

    async def listing(context, params):
        return mcp_types.ListToolsResult(tools=[mcp_types.Tool(
            name="echo", description="Return the same value for distinct selected inputs.",
            input_schema={"type": "object", "properties": {"text": {"type": "string"}},
                          "required": ["text"]})])

    async def calling(context, params):
        nonlocal alpha_count
        label = params.arguments["text"]
        observed["tools"].append({"name": params.name, "arguments": dict(params.arguments)})
        if label == "alpha":
            alpha_count += 1
        if label == "beta" or alpha_count == 2:
            entered[label].set()
            await release[label].wait()
        observed["returns"].append(label)
        # Equal result bytes are deliberate: they must never select an invocation.
        return mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text="same")], is_error=False)

    server = Server("facade-test", on_list_tools=listing, on_call_tool=calling)
    recorder = AgentRecorder(path, capture="content", all_model_calls_recorded=True).start()
    conversation = recorder.conversation("parallel")
    tasks = []
    try:
        async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
            async with Client(server) as native:
                tools = recorder.mcp(native)
                with conversation.turn("Choose two tools from one alternative."):
                    await tools.list_tools()
                    messages = [{"role": "user", "content": "Choose two tools from one alternative."}]
                    payload = {"model": "fixture-model", "messages": messages, "n": 2}
                    with conversation.model_call(payload, create=model.chat.completions.create) as call:
                        response = await call.create()
                    assert len(response.choices) == 2
                    selected = response.choices[0]
                    choices = [call.choice(item.function.name, json.loads(item.function.arguments),
                                           choice_index=selected.index, tool_index=index)
                               for index, item in enumerate(selected.message.tool_calls)]
                    with choices[0].run():
                        earlier = await tools.call_tool("echo", {"text": "alpha"})
                    assert earlier.content[0].text == "same"

                    async def execute(index, label):
                        with choices[index].run() as attempt:
                            result = await tools.call_tool("echo", {"text": label})
                        message = {"role": "tool", "tool_call_id": "call_" + label,
                                   "content": result.content[0].text}
                        assert attempt.answer(message) is message
                        return message

                    tasks = [asyncio.create_task(execute(0, "alpha")), asyncio.create_task(execute(1, "beta"))]
                    await asyncio.gather(*(event.wait() for event in entered.values()))
                    release["beta"].set()
                    beta = await tasks[1]
                    release["alpha"].set()
                    alpha = await tasks[0]
                    messages += [selected.message.to_dict(mode="json", use_api_names=True, exclude_unset=True), alpha, beta]
                    with conversation.model_call({"model": "fixture-model", "messages": messages},
                                                 create=model.chat.completions.create) as followup:
                        await followup.create()
    finally:
        for event in release.values():
            event.set()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        conversation.close()
        closed = await recorder.aclose()
        if path is not None:
            assert closed.writer_stopped and closed.portable
    return observed


@pytest.mark.parametrize("reject_selected", [False, True])
def test_native_alternatives_parallel_and_selected_later_attempt(tmp_path, run_sdk_async, monkeypatch, reject_selected):
    baseline = run_sdk_async(parallel_host(None))
    original = Recorder.finish_operation
    terminals = []

    def finish(recorder, ticket, **kwargs):
        operation = json.loads(ticket.encoded)
        if operation["method"] == "tools/call":
            # Completion order: earlier alpha, beta, selected alpha. Reject only the last.
            receipt = (CaptureResult("rejected", "queue_full") if reject_selected and len(terminals) == 2
                       else original(recorder, ticket, **kwargs))
            terminals.append(receipt)
            return receipt
        return original(recorder, ticket, **kwargs)

    monkeypatch.setattr(Recorder, "finish_operation", finish)
    path = tmp_path / "parallel.sqlite"
    captured = run_sdk_async(parallel_host(path))
    assert captured == baseline
    assert captured["tools"] == [{"name": "echo", "arguments": {"text": label}}
                                 for label in ("alpha", "alpha", "beta")]
    assert captured["returns"] == ["alpha", "beta", "alpha"]
    assert [row.status for row in terminals] == ["accepted", "accepted", "rejected" if reject_selected else "accepted"]
    events, links = persisted(path)
    # Both completions remain recorded, even though the host executes only choice zero.
    decisions = [row for row in events if row["kind"] == "model.tool_call"]
    assert len(decisions) == 6  # Three native decisions per each of two actual responses.
    requests = [row for row in events if row["kind"] == "model.request"]
    answer_links = [json.loads(row["details_json"]) for row in links if row["relation"] == "answers"]
    bound_results = {row["result_event_id"] for row in answer_links}
    assert terminals[0].event_id not in bound_results, "Equal earlier result bytes cannot replace the selected invocation."
    assert terminals[1].event_id in bound_results
    if reject_selected:
        assert bound_results == {terminals[1].event_id}
        assert requests[-1]["details"]["unresolved_answers"] == [
            {"pointer": "/messages/2/content", "reason": "capture_unavailable"}]
    else:
        assert bound_results == {terminals[1].event_id, terminals[2].event_id}
        assert "unresolved_answers" not in requests[-1]["details"]
    assert [row["details"]["provider_ref"] for row in decisions] == [
        "call_alpha", "call_beta", "call_unselected"] * 2
    selected_decisions = {row["decision_id"] for row in decisions[:2]}
    operation_decisions = {row["decision_id"] for row in events if row["kind"] == "mcp.request" and row["method"] == "tools/call"}
    assert operation_decisions == selected_decisions


class Frames(httpx2.AsyncByteStream):
    def __init__(self):
        self.reads = self.closes = 0
        self.frames = []
        for text, finish in (("one", None), ("two", "stop")):
            chunk = {"id": "stream", "object": "chat.completion.chunk", "created": 0,
                     "model": "fixture-model", "choices": [{"index": 0, "delta": {"content": text},
                                                              "finish_reason": finish}]}
            self.frames.append(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.frames.append(b"data: [DONE]\n\n")

    async def __aiter__(self):
        while self.frames:
            self.reads += 1
            yield self.frames.pop(0)

    async def aclose(self):
        self.closes += 1


async def stream_host(path, early, *, single_step=False):
    frames, requests = Frames(), []

    async def provider(request):
        requests.append(request.content)
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=frames)

    recorder = AgentRecorder(path, capture="content").start()
    conversation = recorder.conversation("stream")
    chunks = []
    try:
        async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
            with conversation.turn("Stream text."):
                payload = {"model": "fixture-model", "messages": [{"role": "user", "content": "Stream text."}], "stream": True}
                with conversation.model_call(payload, create=model.chat.completions.create) as call:
                    stream = await call.create()
                    assert frames.reads == 0, "Recording must not pre-consume the host's stream."
                    try:
                        if single_step:
                            chunk = await anext(stream)
                            chunks.append(chunk.to_dict(mode="json", use_api_names=True, exclude_unset=True))
                        else:
                            async for chunk in stream:
                                chunks.append(chunk.to_dict(mode="json", use_api_names=True, exclude_unset=True))
                                if early:
                                    break
                    finally:
                        await (stream.aclose() if single_step else stream.close())
    finally:
        conversation.close()
        closed = await recorder.aclose()
        if path is not None:
            assert closed.writer_stopped and closed.portable
    return requests, chunks, frames.reads, frames.closes


@pytest.mark.parametrize("early", [False, True])
def test_sdk_stream_consumption_and_host_close_are_unchanged(tmp_path, run_sdk_async, early):
    baseline = run_sdk_async(stream_host(None, early))
    path = tmp_path / "stream.sqlite"
    assert run_sdk_async(stream_host(path, early)) == baseline
    assert len(baseline[1]) == (1 if early else 2)
    assert baseline[2:] == (1 if early else 3, 1)
    events, _ = persisted(path)
    terminal = [row for row in events if row["kind"] == "model.response"]
    assert len(terminal) == 1
    assert terminal[0]["state"] == ("partial" if early else "complete")


def test_sdk_stream_single_step_and_aclose_with_or_without_recording(tmp_path, run_sdk_async):
    disabled = run_sdk_async(stream_host(None, True, single_step=True))
    path = tmp_path / "single-step.sqlite"
    assert run_sdk_async(stream_host(path, True, single_step=True)) == disabled
    requests, chunks, reads, closes = disabled
    assert len(requests) == len(chunks) == reads == closes == 1
    assert chunks[0]["choices"][0]["delta"]["content"] == "one"
    events, _ = persisted(path)
    assert [row["state"] for row in events if row["kind"] == "model.response"] == ["partial"]


@pytest.mark.parametrize("failure", ["http_error", "cancel"])
def test_native_model_failure_identity_and_cleanup_are_preserved(tmp_path, run_sdk_async, failure):
    async def run(path):
        entered = asyncio.Event()
        observed = []

        async def provider(request):
            entered.set()
            if failure == "cancel":
                await asyncio.Event().wait()
            return httpx2.Response(503, json={"error": {"message": "fixture outage"}})

        recorder = AgentRecorder(path, capture="content").start()
        conversation = recorder.conversation("failure")
        try:
            async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                    http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
                native = model.chat.completions.create

                @wraps(native)
                async def observe_native(**kwargs):
                    try:
                        return await native(**kwargs)
                    except BaseException as error:
                        observed.append(error)
                        raise

                async def submit():
                    with conversation.turn("Preserve native failure."):
                        with conversation.model_call({"model": "fixture-model", "messages": []},
                                                     create=observe_native) as call:
                            await call.create()

                task = asyncio.create_task(submit())
                try:
                    await entered.wait()
                    if failure == "cancel":
                        task.cancel()
                    with pytest.raises(BaseException) as caught:
                        await task
                    assert len(observed) == 1
                    assert caught.value is observed[0]
                    if failure == "cancel":
                        assert isinstance(caught.value, asyncio.CancelledError)
                    else:
                        assert caught.value.status_code == 503
                finally:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        finally:
            conversation.close()
            closed = await recorder.aclose()
            if path is not None:
                assert closed.writer_stopped and closed.portable

    run_sdk_async(run(None))
    path = tmp_path / "failure.sqlite"
    run_sdk_async(run(path))
    events, _ = persisted(path)
    terminal = [row for row in events if row["kind"] == "model.response"]
    assert len(terminal) == 1
    assert terminal[0]["state"] == ("cancelled" if failure == "cancel" else "error")


def echo_server(observed):
    async def listing(context, params):
        return mcp_types.ListToolsResult(tools=[mcp_types.Tool(
            name="echo", input_schema={"type": "object", "properties": {"text": {"type": "string"}},
                                       "required": ["text"]})])

    async def calling(context, params):
        observed.append({"name": params.name, "arguments": dict(params.arguments)})
        return mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text=params.arguments["text"])],
                                       is_error=False)

    return Server("facade-ownership", on_list_tools=listing, on_call_tool=calling)


@pytest.mark.parametrize("mutation", ["replace", "shift", "replace_field"])
def test_deferred_native_request_resolves_messages_at_actual_await(tmp_path, run_sdk_async, mutation):
    async def run(path):
        observed, requests = [], []

        async def provider(request):
            requests.append(json.loads(request.content))
            return httpx2.Response(200, json=COMPLETION)

        recorder = AgentRecorder(path, capture="content").start()
        conversation = recorder.conversation("deferred")
        try:
            async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                    http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
                async with Client(echo_server(observed)) as native:
                    tools = recorder.mcp(native)
                    with conversation.turn("Prepare one answer."):
                        await tools.list_tools()
                        with conversation.model_call({"messages": []}) as selection:
                            selection.done({"tool": "echo", "arguments": {"text": "original"}})
                        choice = selection.choice("echo", {"text": "original"})
                        with choice.run() as attempt:
                            result = await tools.call_tool("echo", {"text": "original"})
                        bound = {"role": "tool", "tool_call_id": "call_original", "content": result.content[0].text}
                        assert attempt.answer(bound) is bound
                        messages = [bound]
                        payload = {"model": "fixture-model", "messages": messages}
                        with conversation.model_call(payload, create=model.chat.completions.create) as call:
                            pending = call.create()
                            assert requests == [], "Creating a native coroutine must remain lazy."
                            if mutation == "replace":
                                messages[0] = {"role": "tool", "content": bound["content"]}  # Unbound message at same position.
                            elif mutation == "shift":
                                messages.insert(0, {"role": "user", "content": "An intervening message."})
                            else:
                                payload["messages"] = [{"role": "user", "content": "Replacement field."}]
                            response = await pending
                            assert response.id == "completion"
        finally:
            conversation.close()
            closed = await recorder.aclose()
            if path is not None:
                assert closed.writer_stopped and closed.portable
        return observed, requests

    baseline = run_sdk_async(run(None))
    path = tmp_path / "deferred.sqlite"
    assert run_sdk_async(run(path)) == baseline
    assert baseline[0] == [{"name": "echo", "arguments": {"text": "original"}}]
    assert len(baseline[1]) == 1
    events, links = persisted(path)
    submitted = [row for row in events if row["kind"] == "model.request"][-1]
    answer_links = [row for row in links if row["relation"] == "answers"]
    if mutation == "replace":
        assert answer_links == [], "A new equal object cannot inherit the former occupant's binding."
        assert submitted["details"]["unresolved_answers"] == [
            {"pointer": "/messages/0/content", "reason": "binding_key_missing"}]
    else:
        assert "unresolved_answers" not in submitted["details"]
        assert len(answer_links) == 1
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            pointer = "/messages/1/content" if mutation == "shift" else "/messages/0/content"
            assert db.execute("SELECT target_pointer FROM answer_occurrences").fetchall() == [(pointer,)]


@pytest.mark.parametrize("boundary", ["closed_attempt", "old_choice", "other_live_turn"])
def test_mcp_attempt_scope_never_borrows_another_turn(tmp_path, run_sdk_async, boundary):
    async def run(path):
        observed = []
        recorder = AgentRecorder(path, capture="content").start()
        origin, other = recorder.conversation("origin"), recorder.conversation("other")
        try:
            async with Client(echo_server(observed)) as native:
                tools = recorder.mcp(native)
                with origin.turn("Originating turn."):
                    await tools.list_tools()
                    with origin.model_call({"messages": []}) as call:
                        call.done({"tool": "echo", "arguments": {"text": "selected"}})
                    choice = call.choice("echo", {"text": "selected"})
                    if boundary == "closed_attempt":
                        with choice.run() as attempt:
                            pending = tools.call_tool("echo", {"text": "selected"})
                    elif boundary == "other_live_turn":
                        with choice.run() as attempt:
                            with other.turn("Different live conversation."):
                                result = await tools.call_tool("echo", {"text": "selected"})
                if boundary != "other_live_turn":
                    with origin.turn("Later turn."):
                        if boundary == "closed_attempt":
                            result = await pending
                        else:
                            with choice.run() as attempt:
                                result = await tools.call_tool("echo", {"text": "selected"})
                        message = {"role": "tool", "tool_call_id": "call_selected", "content": result.content[0].text}
                        assert attempt.answer(message) is message
                        with origin.model_call({"messages": [message]}) as submitted:
                            submitted.done({"answer": "selected"})
                assert result.content[0].text == "selected"
        finally:
            origin.close()
            other.close()
            closed = await recorder.aclose()
            if path is not None:
                assert closed.writer_stopped and closed.portable
        return observed

    baseline = run_sdk_async(run(None))
    path = tmp_path / "scope.sqlite"
    assert run_sdk_async(run(path)) == baseline == [{"name": "echo", "arguments": {"text": "selected"}}]
    events, links = persisted(path)
    decision = next(row for row in events if row["kind"] == "model.tool_call")
    tool_requests = [row for row in events if row["kind"] == "mcp.request" and row["method"] == "tools/call"]
    if boundary == "other_live_turn":
        assert len(tool_requests) == 1
        assert tool_requests[0]["turn_id"] == decision["turn_id"]
        assert tool_requests[0]["decision_id"] == decision["decision_id"]
    else:
        assert tool_requests == [], "Late native work must not acquire the ambient later turn."
        assert not [row for row in links if row["relation"] == "answers"]
        submitted = [row for row in events if row["kind"] == "model.request"][-1]
        assert submitted["turn_id"] != decision["turn_id"]
        assert submitted["details"]["unresolved_answers"] == [
            {"pointer": "/messages/0/content", "reason": "capture_unavailable"}]


def test_host_initiated_mcp_records_actual_work_without_a_model_choice(tmp_path, run_sdk_async):
    async def run(path):
        observed = []
        recorder = AgentRecorder(path, capture="content").start()
        conversation = recorder.conversation("host")
        try:
            async with Client(echo_server(observed)) as native:
                tools = recorder.mcp(native)
                with conversation.turn("Refresh local context."):
                    await tools.list_tools()
                    operation = conversation.host_call("echo", {"text": "host selected"})
                    with operation.run():
                        result = await tools.call_tool("echo", {"text": "host selected"})
                    assert result.content[0].text == "host selected"
                    assert result.is_error is False
        finally:
            conversation.close()
            closed = await recorder.aclose()
            if path is not None:
                assert closed.writer_stopped and closed.portable
        return observed

    baseline = run_sdk_async(run(None))
    path = tmp_path / "host.sqlite"
    assert run_sdk_async(run(path)) == baseline == [{"name": "echo", "arguments": {"text": "host selected"}}]
    events, links = persisted(path)
    assert not [row for row in events if row["kind"].startswith("model.")]
    dispatches = [row for row in events if row["kind"] == "host.dispatch"]
    assert len(dispatches) == 1
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        operations = db.execute("SELECT decision_id,dispatch_event_id,link_basis,status FROM operations WHERE method='tools/call'").fetchall()
    assert operations == [(None, dispatches[0]["event_id"], "host_hook", "ok")]
    assert not [row for row in links if row["relation"] in ("answers", "dispatch_source")]


def test_deferred_model_from_closed_turn_does_not_borrow_new_turn(tmp_path, run_sdk_async):
    async def run(path):
        requests = []

        async def provider(request):
            requests.append(request.content)
            return httpx2.Response(200, json=COMPLETION)

        recorder = AgentRecorder(path, capture="content").start()
        conversation = recorder.conversation("late-model")
        try:
            async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                    http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
                with conversation.turn("Original model turn."):
                    with conversation.model_call({"model": "fixture-model", "messages": []},
                                                 create=model.chat.completions.create) as call:
                        pending = call.create()
                assert requests == []
                with conversation.turn("A different later turn."):
                    response = await pending
                    assert response.id == "completion"
        finally:
            conversation.close()
            closed = await recorder.aclose()
            if path is not None:
                assert closed.writer_stopped and closed.portable
        return requests

    baseline = run_sdk_async(run(None))
    path = tmp_path / "late-model.sqlite"
    assert run_sdk_async(run(path)) == baseline
    assert len(baseline) == 1
    events, _ = persisted(path)
    assert not [row for row in events if row["kind"].startswith("model.")]
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT count(*) FROM turns").fetchone()[0] == 2


async def native_selection_host(path, strict, *, capture="content", selected_indices=(0, 0),
                                completion=COMPLETION, selected_position=0, expected_error=None):
    """Native peers own results; side-channel spies verify exact return identity."""
    from types import SimpleNamespace
    observed = {"requests": [], "tools": []}
    model_values, tool_values = [], []

    async def provider(request):
        observed["requests"].append(request.content)
        return httpx2.Response(200, json=completion)

    async def listing(context, params):
        return mcp_types.ListToolsResult(tools=[mcp_types.Tool(
            name="echo", input_schema={"type": "object", "properties": {"text": {"type": "string"}},
                                       "required": ["text"]})])

    async def calling(context, params):
        observed["tools"].append({"name": params.name, "arguments": dict(params.arguments)})
        return mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text=params.arguments["text"])])

    with AgentRecorder(path, strict=strict, capture=capture) as recorder:
        conv = recorder.conversation("native-selection")
        server = Server("native-selection", on_list_tools=listing, on_call_tool=calling)
        async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
            async with Client(server) as native:
                native_create, native_tool = model.chat.completions.create, native.call_tool

                @wraps(native_create)
                async def create(**kwargs):
                    value = await native_create(**kwargs)
                    model_values.append(value)
                    return value

                async def call_tool(*args, **kwargs):
                    value = await native_tool(*args, **kwargs)
                    tool_values.append(value)
                    return value

                tools = recorder.mcp(SimpleNamespace(list_tools=native.list_tools, call_tool=call_tool))
                with conv.turn("Echo alpha"):
                    payload = {"model": "fixture-model", "messages": [{"role": "user", "content": "Echo alpha"}]}
                    with conv.model_call(payload, create=create) as call:
                        response = await call.create()
                    assert response is model_values[0], "Recording must return the exact genuine SDK response."
                    native_choice = response.choices[0].message.tool_calls[selected_position]
                    arguments = json.loads(native_choice.function.arguments)
                    if expected_error:
                        with pytest.raises(IntegrationError, match=expected_error):
                            call.choice(native_choice.function.name, arguments,
                                        choice_index=selected_indices[0], tool_index=selected_indices[1])
                        return observed, recorder.diagnostics
                    selected = call.choice(native_choice.function.name, arguments,
                                           choice_index=selected_indices[0], tool_index=selected_indices[1])
                    with selected.run() as attempt:
                        value = await tools.call_tool(native_choice.function.name, arguments)
                    assert value is tool_values[0], "Recording must return the exact genuine MCP result."
                    message = {"role": "tool", "content": value.content[0].text}
                    assert attempt.answer(message) is message
                    observed["answer"] = message["content"]
                    payload["messages"].extend([
                        response.choices[0].message.to_dict(mode="json", use_api_names=True, exclude_unset=True),
                        message])
                    with conv.model_call(payload, create=create) as followup:
                        assert await followup.create() is model_values[1]
                diagnostics = recorder.diagnostics
    return observed, diagnostics


@pytest.mark.parametrize("enabled", [False, True], ids=["disabled", "enabled"])
@pytest.mark.parametrize("strict", [False, True], ids=["ordinary", "strict"])
def test_native_selection_preserves_work_with_and_without_capture(tmp_path, run_sdk_async, enabled, strict):
    baseline, _ = run_sdk_async(native_selection_host(None, False))
    path = tmp_path / "selection.sqlite" if enabled else None
    observed, diagnostics = run_sdk_async(native_selection_host(path, strict))
    assert observed == baseline
    assert len(observed["requests"]) == 2
    assert observed["tools"] == [{"name": "echo", "arguments": {"text": "alpha"}}]
    assert observed["answer"] == "alpha"
    assert not any(note["reason"] == "choice_unavailable" for note in diagnostics), (
        "No capture is not evidence of a bad native selection.")
    assert sorted(item.name for item in tmp_path.iterdir()) == (["selection.sqlite"] if enabled else [])
    if enabled:
        events, _ = persisted(path)
        assert len([event for event in events if event["kind"] == "mcp.response"]) == 1


@pytest.mark.parametrize("strict", [False, True], ids=["ordinary", "strict"])
@pytest.mark.parametrize("gap", ["projection", "decision_limit"])
def test_native_selection_with_missing_capture_stays_unknown(tmp_path, run_sdk_async, monkeypatch, strict, gap):
    options = {}
    if gap == "decision_limit":
        completion = {**COMPLETION, "choices": [{"index": 0, "finish_reason": "tool_calls",
            "message": {"role": "assistant", "content": None,
                        "tool_calls": [tool(str(index)) for index in range(65)]}}]}
        options = {"completion": completion, "selected_position": 64, "selected_indices": (0, 64)}
    baseline, _ = run_sdk_async(native_selection_host(None, False, **options))
    if gap == "projection":
        from evidattice.integrations import _model_capture
        def unavailable(*args, **kwargs):
            raise ValueError("capture projection is unavailable")
        monkeypatch.setattr(_model_capture, "project_model", unavailable)
    path = tmp_path / "capture-gap.sqlite"
    observed, diagnostics = run_sdk_async(native_selection_host(path, strict, **options))
    assert observed == baseline
    assert len(observed["requests"]) == 2 and len(observed["tools"]) == 1
    assert any(note["reason"] == "capture_unavailable" for note in diagnostics)
    assert not any(note["reason"] == "choice_unavailable" for note in diagnostics)
    events, links = persisted(path)
    request = [event for event in events if event["kind"] == "model.request"][-1]
    assert request["details"]["unresolved_answers"] == [
        {"pointer": "/messages/2/content", "reason": "capture_unavailable"}]
    assert not [link for link in links if link["relation"] == "answers"]


@pytest.mark.parametrize("capture", ["content", "metadata"])
@pytest.mark.parametrize("strict", [False, True], ids=["ordinary", "strict"])
def test_complete_native_evidence_retains_invalid_position_feedback(tmp_path, run_sdk_async, capture, strict):
    observed, diagnostics = run_sdk_async(native_selection_host(
        tmp_path / "bad-position.sqlite", strict, capture=capture, selected_indices=(9, 0),
        expected_error="choice_unavailable" if strict else None))
    assert any(note["reason"] == "choice_unavailable" for note in diagnostics)
    assert len(observed["requests"]) == (1 if strict else 2)
    assert len(observed["tools"]) == (0 if strict else 1)


@pytest.mark.parametrize("indices", [
    (-1, 0),
    (True, 0),
])
def test_invalid_index_shape_is_strict_misuse_even_without_capture(tmp_path, run_sdk_async, indices):
    observed, diagnostics = run_sdk_async(native_selection_host(
        None, True, selected_indices=indices, expected_error="choice_unavailable"))
    assert len(observed["requests"]) == 1 and not observed["tools"]
    assert any("nonnegative integer" in note["hint"] for note in diagnostics)
    assert list(tmp_path.iterdir()) == []


def test_partial_native_stream_cannot_disprove_a_host_selection(tmp_path, run_sdk_async):
    async def host():
        frames = Frames()
        async def provider(request):
            return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=frames)
        with AgentRecorder(tmp_path / "partial-selection.sqlite", strict=True) as recorder:
            conv = recorder.conversation("partial-selection")
            async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                    http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
                with conv.turn("Read only the first chunk"):
                    with conv.model_call({"model": "fixture-model", "messages": [], "stream": True},
                                         create=model.chat.completions.create) as call:
                        stream = await call.create()
                        try:
                            chunk = await stream.__anext__()
                            assert chunk.choices[0].delta.content == "one"
                        finally:
                            await stream.close()
                    # Partial capture cannot establish whether this position exists.
                    selected = call.choice("local", {}, choice_index=0, tool_index=0)
                    native = {"host": "selection"}
                    with selected.run(local=True) as attempt:
                        assert attempt.call(lambda: native) is native
                    assert not any(note["reason"] == "choice_unavailable" for note in recorder.diagnostics)
        assert (frames.reads, frames.closes) == (1, 1)
    run_sdk_async(host())


@pytest.mark.parametrize("flavor", ["client", "session", "session_legacy"])
@pytest.mark.parametrize("order", ["gather_then_closed", "closed_then_gather"])
def test_mcp_auto_detection_concurrency_and_closed_attempt_both_orders(
        tmp_path, run_sdk_async, monkeypatch, flavor, order):
    import sys
    import types as py_types

    from mcp import MCPError
    from evidattice.integrations._common import capture_scope, claim_evidence
    from evidattice.integrations._mcp_capture import OperationEvidence, _OperationObserver
    from evidattice.integrations._mcp_native import _translate_error, _translate_result

    class LegacySessionDouble:
        def __init__(self, target):
            self._target = target

        async def list_tools(self, cursor=None, *, params=None):
            return await self._target.list_tools(params=params)

        async def call_tool(self, name, arguments=None, read_timeout_seconds=None,
                            progress_callback=None, *, meta=None):
            return await self._target.call_tool(
                name, arguments, read_timeout_seconds, progress_callback, meta=meta,
            )

    class LegacyObserverStub(_OperationObserver):
        def list_tools(self, cursor=None, *, params=None, evidence=None):
            evidence = claim_evidence(evidence, OperationEvidence)
            scope = capture_scope(evidence, self._recorder)
            return self._execute(self._native_list, (cursor,), {"params": params}, scope, evidence,
                                 method="tools/list", name=None,
                                 arguments={"cursor": cursor, "params": params}, decision=None)

        def call_tool(self, name, arguments=None, read_timeout_seconds=None,
                      progress_callback=None, *, meta=None, evidence=None, decision=None):
            evidence = claim_evidence(evidence, OperationEvidence)
            scope = capture_scope(evidence, self._recorder)
            return self._execute(self._native_call,
                                 (name, arguments, read_timeout_seconds, progress_callback),
                                 {"meta": meta}, scope, evidence, method="tools/call", name=name,
                                 arguments=arguments, decision=decision)

    if flavor == "session_legacy":
        legacy_module = py_types.ModuleType("evidattice.integrations.mcp_session_legacy")
        legacy_module.wrap_session = lambda recorder, native, *, client_id, server_key=None, retention_policy=None: (
            LegacyObserverStub(recorder, native, client_id, server_key,
                               _translate_result, _translate_error, retention_policy)
        )
        monkeypatch.setitem(sys.modules, "evidattice.integrations.mcp_session_legacy", legacy_module)

    async def exercise():
        entered = {label: asyncio.Event() for label in ("alpha", "beta")}
        release = {label: asyncio.Event() for label in ("alpha", "beta")}

        async def listing(context, params):
            return mcp_types.ListToolsResult(tools=[mcp_types.Tool(
                name="echo",
                input_schema={"type": "object", "properties": {"text": {"type": "string"}},
                              "required": ["text"]},
            )])

        async def calling(context, params):
            label = params.arguments["text"]
            if label == "boom":
                raise MCPError(-32602, "native error preserved")
            if label in entered:
                entered[label].set()
                await asyncio.wait_for(release[label].wait(), timeout=5)
            return mcp_types.CallToolResult(
                content=[mcp_types.TextContent(type="text", text=label)], is_error=False,
            )

        server = Server("mcp-concurrency", on_list_tools=listing, on_call_tool=calling)
        path = tmp_path / f"{flavor}-{order}.sqlite"
        recorder = AgentRecorder(path, capture="content").start()
        conv_a = recorder.conversation("conv-a")
        conv_b = recorder.conversation("conv-b")
        conv_late = recorder.conversation("conv-late")
        try:
            async with Client(server) as native_client:
                target = (native_client if flavor == "client"
                          else native_client.session if flavor == "session"
                          else LegacySessionDouble(native_client.session))
                tools = recorder.mcp(target, name=f"mcp-{flavor}")
                assert tools.kind == flavor
                assert tools._resolved is None

                async def run_concurrent_gather():
                    async def one(conv, label):
                        with conv.turn(f"turn-{label}"):
                            with conv.model_call({"messages": []}) as call:
                                call.done({"tool": "echo", "text": label})
                            choice = call.choice("echo", {"text": label})
                            with choice.run() as attempt:
                                res = await tools.call_tool("echo", {"text": label})
                            msg = {"role": "tool", "content": res.content[0].text}
                            attempt.answer(msg)
                            with conv.model_call({"messages": [msg]}) as follow:
                                follow.done({"ok": label})
                            return res.content[0].text

                    task_a = asyncio.create_task(one(conv_a, "alpha"))
                    task_b = asyncio.create_task(one(conv_b, "beta"))
                    try:
                        await asyncio.wait_for(
                            asyncio.gather(entered["alpha"].wait(), entered["beta"].wait()),
                            timeout=5,
                        )
                        release["beta"].set()
                        release["alpha"].set()
                        return await asyncio.gather(task_a, task_b)
                    finally:
                        release["alpha"].set()
                        release["beta"].set()
                        for task in (task_a, task_b):
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(task_a, task_b, return_exceptions=True)

                async def run_closed_attempt_and_error():
                    with conv_late.turn("originating-late"):
                        with conv_late.model_call({"messages": []}) as call:
                            call.done({"tool": "echo", "text": "late"})
                        choice = call.choice("echo", {"text": "late"})
                        with choice.run() as closed_attempt:
                            pending = tools.call_tool("echo", {"text": "late"})
                    with conv_late.turn("later-turn"):
                        late_res = await pending
                        assert late_res.content[0].text == "late"
                        with conv_late.host_call("echo", {"text": "boom"}).run():
                            with pytest.raises(MCPError) as caught:
                                await tools.call_tool("echo", {"text": "boom"})
                        assert caught.value.code == -32602
                        msg = {"role": "tool", "content": late_res.content[0].text}
                        closed_attempt.answer(msg)
                        with conv_late.model_call({"messages": [msg]}) as submitted:
                            submitted.done({"ok": "late"})

                if order == "gather_then_closed":
                    results = await run_concurrent_gather()
                    cached = tools._resolved
                    assert cached is not None
                    await run_closed_attempt_and_error()
                    assert tools._resolved is cached
                else:
                    await run_closed_attempt_and_error()
                    cached = tools._resolved
                    assert cached is not None
                    results = await run_concurrent_gather()
                    assert tools._resolved is cached
                assert results == ["alpha", "beta"]
        finally:
            conv_a.close()
            conv_b.close()
            conv_late.close()
            closed = await recorder.aclose()
            assert closed.writer_stopped and closed.portable
        return path

    path = run_sdk_async(exercise())
    events, links = persisted(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        ops = [dict(row) for row in db.execute(
            "SELECT o.turn_id, o.decision_id, o.status, a.body_text FROM operations o "
            "JOIN events s ON s.event_id=o.start_event_id "
            "LEFT JOIN artifacts a ON a.artifact_id=s.payload_ref "
            "WHERE o.method='tools/call' ORDER BY s.sequence"
        )]
    # Only alpha, beta, and boom (in later-turn) may be recorded; late closed_attempt MUST NOT be recorded.
    arg_texts = [json.loads(op["body_text"])["arguments"]["text"] for op in ops]
    assert sorted(arg_texts) == ["alpha", "beta", "boom"]
    by_arg = {json.loads(op["body_text"])["arguments"]["text"]: op for op in ops}
    assert by_arg["alpha"]["turn_id"] != by_arg["beta"]["turn_id"]
    assert by_arg["alpha"]["decision_id"] != by_arg["beta"]["decision_id"]
    assert by_arg["alpha"]["status"] == by_arg["beta"]["status"] == "ok"
    assert by_arg["boom"]["status"] == "protocol_error"
    answer_links = [row for row in links if row["relation"] == "answers"]
    assert len(answer_links) == 2
    late_requests = [row for row in events if row["kind"] == "model.request"
                     and row["details"].get("unresolved_answers")]
    assert len(late_requests) == 1
    assert late_requests[0]["details"]["unresolved_answers"] == [
        {"pointer": "/messages/0/content", "reason": "capture_unavailable"}]


class SyncFrames(httpx2.SyncByteStream):
    def __init__(self):
        self.reads = self.closes = 0
        self.frames = []
        for text, finish in (("one", None), ("two", "stop")):
            chunk = {"id": "sync-stream", "object": "chat.completion.chunk", "created": 0,
                     "model": "fixture-model", "choices": [{"index": 0, "delta": {"content": text},
                                                              "finish_reason": finish}]}
            self.frames.append(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.frames.append(b"data: [DONE]\n\n")

    def __iter__(self):
        while self.frames:
            self.reads += 1
            yield self.frames.pop(0)

    def close(self):
        self.closes += 1


def test_sync_openai_create_nonstreaming_streaming_error_and_single_arg_choice(tmp_path):
    import inspect as py_inspect
    from openai import OpenAI
    from evidattice.testing import assert_evidence

    final_reply = {"id": "final", "object": "chat.completion", "created": 0,
                   "model": "fixture-model", "choices": [
                       {"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]}

    def run_sync_roundtrip(path, *, mutate=False, enabled=True):
        scripted = [SINGLE_COMPLETION, final_reply]
        observed_bodies = []

        def provider(request):
            observed_bodies.append(json.loads(request.content))
            return httpx2.Response(200, json=scripted.pop(0))

        with AgentRecorder(path, enabled=enabled, strict=True) as rec:
            conv = rec.conversation("sync-chat")
            with OpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                        http_client=httpx2.Client(transport=httpx2.MockTransport(provider), trust_env=False)) as client:
                with conv.turn("Call echo synchronously"):
                    messages = [{"role": "user", "content": "Call echo synchronously"}]
                    with conv.model_call({"model": "fixture-model", "messages": messages},
                                         create=client.chat.completions.create) as call:
                        response = call.create()
                        assert not py_inspect.iscoroutine(response)
                    tc = response.choices[0].message.tool_calls[0]
                    chosen = call.choice(tc)
                    with chosen.run(local=True) as attempt:
                        value = attempt.call(lambda: "alpha")
                    tool_msg = attempt.answer({"role": "tool", "tool_call_id": tc.id, "content": value})
                    copied = dict(tool_msg)
                    if mutate:
                        copied["content"] = "mutated"
                    messages += [
                        response.choices[0].message.to_dict(mode="json", use_api_names=True, exclude_unset=True),
                        copied,
                    ]
                    with conv.model_call({"model": "fixture-model", "messages": messages},
                                         create=client.chat.completions.create) as followup:
                        second = followup.create()
                        assert not py_inspect.iscoroutine(second)
                        assert second.id == "final"
        return observed_bodies

    # Disabled sync controls create zero files.
    baseline = run_sync_roundtrip(None)
    assert run_sync_roundtrip(tmp_path / "disabled.sqlite", enabled=False) == baseline
    assert not (tmp_path / "disabled.sqlite").exists()

    # Recorded faithful sync roundtrip passes assert_evidence with 1-arg choice + dict(tool_msg).
    ok_path = tmp_path / "sync-ok.sqlite"
    assert run_sync_roundtrip(ok_path) == baseline
    assert assert_evidence(ok_path)["data"]["status"] == "pass"

    # Mutated dict(tool_msg) copy fails gate honestly.
    bad_path = tmp_path / "sync-mutated.sqlite"
    run_sync_roundtrip(bad_path, mutate=True)
    with pytest.raises(AssertionError, match="VERDICT: FAIL"):
        assert_evidence(bad_path)

    # Sync streaming (complete & early close) and sync HTTP 503 error.
    for early in (False, True):
        frames = SyncFrames()
        stream_path = tmp_path / f"sync-stream-{early}.sqlite"
        with AgentRecorder(stream_path, strict=True) as rec:
            conv = rec.conversation("sync-stream")
            with OpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                        http_client=httpx2.Client(
                            transport=httpx2.MockTransport(
                                lambda req: httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=frames)
                            ), trust_env=False)) as client:
                with conv.turn("Stream sync"):
                    with conv.model_call({"model": "fixture-model", "messages": [{"role": "user", "content": "hi"}],
                                          "stream": True}, create=client.chat.completions.create) as call:
                        stream = call.create()
                        assert not py_inspect.iscoroutine(stream)
                        assert frames.reads == 0
                        chunks = []
                        try:
                            for chunk in stream:
                                chunks.append(chunk.choices[0].delta.content)
                                if early:
                                    break
                        finally:
                            stream.close()
        assert chunks == (["one"] if early else ["one", "two"])
        assert frames.closes == 1
        events, _ = persisted(stream_path)
        assert [row["state"] for row in events if row["kind"] == "model.response"] == ["partial" if early else "complete"]

    err_path = tmp_path / "sync-error.sqlite"
    with AgentRecorder(err_path, strict=True) as rec:
        conv = rec.conversation("sync-error")
        with OpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                    http_client=httpx2.Client(
                        transport=httpx2.MockTransport(
                            lambda req: httpx2.Response(503, json={"error": {"message": "sync outage"}})
                        ), trust_env=False)) as client:
            with conv.turn("Fail sync"):
                with pytest.raises(Exception) as caught:
                    with conv.model_call({"model": "fixture-model", "messages": []},
                                         create=client.chat.completions.create) as call:
                        call.create()
                assert caught.value.status_code == 503
    events, _ = persisted(err_path)
    assert [row["state"] for row in events if row["kind"] == "model.response"] == ["error"]


def test_async_openai_mcp_and_anyllm_create_single_arg_choice_and_strict_exit(
        tmp_path, run_sdk_async, monkeypatch):
    import importlib.util
    import sys
    import types as py_types
    from openai.types.chat import ChatCompletion
    from evidattice.testing import assert_evidence

    final_reply = {"id": "final", "object": "chat.completion", "created": 0,
                   "model": "fixture-model", "choices": [
                       {"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]}

    # 1. Async OpenAI + MCP + 1-arg choice(tc) + dict(tool_msg) copy + deferred await under strict=True.
    async def run_async_mcp(path, *, mutate=False):
        observed = []
        scripted = [SINGLE_COMPLETION, final_reply]

        async def provider(request):
            return httpx2.Response(200, json=scripted.pop(0))

        with AgentRecorder(path, strict=True) as rec:
            conv = rec.conversation("async-mcp")
            async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                    http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
                async with Client(echo_server(observed)) as native:
                    tools = rec.mcp(native)
                    with conv.turn("Async MCP flow"):
                        await tools.list_tools()
                        messages = [{"role": "user", "content": "Echo alpha"}]
                        # Deferred await exits model_call cleanly under strict=True (self._created is True).
                        with conv.model_call({"model": "fixture-model", "messages": messages},
                                             create=model.chat.completions.create) as call:
                            pending = call.create()
                        response = await pending
                        tc = response.choices[0].message.tool_calls[0]
                        chosen = call.choice(tc)
                        with chosen.run() as attempt:
                            result = await tools.call_tool(tc.function.name, json.loads(tc.function.arguments))
                        msg = attempt.answer({"role": "tool", "tool_call_id": tc.id,
                                              "content": result.content[0].text})
                        copied = dict(msg)
                        if mutate:
                            copied["content"] = "mutated-mcp"
                        messages += [
                            response.choices[0].message.to_dict(mode="json", use_api_names=True, exclude_unset=True),
                            copied,
                        ]
                        with conv.model_call({"model": "fixture-model", "messages": messages},
                                             create=model.chat.completions.create) as followup:
                            assert (await followup.create()).id == "final"

                        # Omitting call.create() raises IntegrationError under strict=True.
                        with pytest.raises(IntegrationError, match="model_create_missing"):
                            with conv.model_call({"model": "fixture-model", "messages": messages},
                                                 create=model.chat.completions.create):
                                pass

    async_ok = tmp_path / "async-mcp-ok.sqlite"
    run_sdk_async(run_async_mcp(async_ok))
    assert assert_evidence(async_ok)["data"]["status"] == "pass"

    async_bad = tmp_path / "async-mcp-bad.sqlite"
    run_sdk_async(run_async_mcp(async_bad, mutate=True))
    with pytest.raises(AssertionError, match="VERDICT: FAIL"):
        assert_evidence(async_bad)

    # 2. AnyLLM async callable routes via anyllm_ollama.wrap_model (honoring Ollama finish_reason='stop').
    stubbed = "any_llm" not in sys.modules and importlib.util.find_spec("any_llm") is None
    if stubbed:
        monkeypatch.setitem(sys.modules, "any_llm", py_types.ModuleType("any_llm"))
    try:
        ollama_tool = ChatCompletion.construct(**{
            "id": "ollama-1", "object": "chat.completion", "created": 0, "model": "ollama-model",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": None, "tool_calls": [tool("alpha")],
            }}],
        })
        ollama_done = ChatCompletion.construct(**final_reply)
        scripted_ollama = [ollama_tool, ollama_done]

        async def acompletion(model, messages, *, stream=None, **kwargs):
            return scripted_ollama.pop(0)

        acompletion.__module__ = "any_llm.api"

        async def run_anyllm(path):
            with AgentRecorder(path, strict=True) as rec:
                conv = rec.conversation("anyllm")
                with conv.turn("Use ollama"):
                    messages = [{"role": "user", "content": "Use ollama"}]
                    with conv.model_call({"model": "ollama-model", "messages": messages, "stream": False},
                                         create=acompletion) as call:
                        first = await call.create()
                    assert first is ollama_tool
                    assert call.evidence.losses == ()
                    tc = first.choices[0].message.tool_calls[0]
                    chosen = call.choice(tc)
                    with chosen.run(local=True) as attempt:
                        out = attempt.call(lambda: "alpha")
                    msg = attempt.answer({"role": "tool", "tool_call_id": tc.id, "content": out})
                    messages += [
                        first.choices[0].message.to_dict(mode="json", use_api_names=True, exclude_unset=True),
                        dict(msg),
                    ]
                    with conv.model_call({"model": "ollama-model", "messages": messages, "stream": False},
                                         create=acompletion) as followup:
                        assert (await followup.create()) is ollama_done

        anyllm_path = tmp_path / "anyllm.sqlite"
        run_sdk_async(run_anyllm(anyllm_path))
        assert assert_evidence(anyllm_path)["data"]["status"] == "pass"
    finally:
        if stubbed:
            sys.modules.pop("evidattice.integrations.anyllm_ollama", None)


def test_single_arg_choice_ambiguous_missing_dict_and_invalid_id(tmp_path, run_sdk_async):
    from types import SimpleNamespace

    duplicate_completion = {
        "id": "dup", "object": "chat.completion", "created": 0, "model": "fixture-model",
        "choices": [{
            "index": 0, "finish_reason": "tool_calls",
            "message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_dup", "type": "function", "function": {"name": "echo", "arguments": '{"text": "a"}'}},
                {"id": "call_dup", "type": "function", "function": {"name": "echo", "arguments": '{"text": "b"}'}},
                {"id": "call_unique", "type": "function", "function": {"name": "echo", "arguments": '{"text": "u"}'}},
            ]},
        }],
    }

    async def exercise(path, strict):
        async def provider(request):
            return httpx2.Response(200, json=duplicate_completion)

        with AgentRecorder(path, strict=strict) as rec:
            conv = rec.conversation("choice-edges")
            async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                    http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
                with conv.turn("Edge choices"):
                    with conv.model_call({"model": "fixture-model", "messages": []},
                                         create=model.chat.completions.create) as call:
                        response = await call.create()
                    dup_tc = response.choices[0].message.tool_calls[0]
                    unique_tc = response.choices[0].message.tool_calls[2]
                    # 1. Unambiguous SDK object and dict fallback both bind cleanly.
                    assert call.choice(unique_tc).receipt is not None or path is None
                    dict_tc = unique_tc.to_dict(mode="json", use_api_names=True, exclude_unset=True)
                    assert call.choice(dict_tc).receipt is not None or path is None
                    # 2. Ambiguous provider_ref is never guessed; explicit indices disambiguate.
                    if path is not None:
                        if strict:
                            with pytest.raises(IntegrationError, match="choice_unavailable"):
                                call.choice(dup_tc)
                        else:
                            ambig = call.choice(dup_tc)
                            assert ambig.receipt is None
                        disambig = call.choice(dup_tc, choice_index=0, tool_index=1)
                        assert disambig.receipt is not None
                        # 3. Missing id on complete response -> choice_unavailable.
                        absent = SimpleNamespace(id="call_absent", function=SimpleNamespace(name="echo", arguments="{}"))
                        if strict:
                            with pytest.raises(IntegrationError, match="choice_unavailable"):
                                call.choice(absent)
                        else:
                            assert call.choice(absent).receipt is None
                    # 4. Invalid id shape -> choice_unavailable even when disabled.
                    bad = SimpleNamespace(id="", function=SimpleNamespace(name="echo", arguments="{}"))
                    if strict:
                        with pytest.raises(IntegrationError, match="choice_unavailable"):
                            call.choice(bad)
                    else:
                        assert call.choice(bad).receipt is None
            return rec.diagnostics

    for strict in (False, True):
        diag = run_sdk_async(exercise(tmp_path / f"choice-{strict}.sqlite", strict))
        assert any(note["reason"] == "choice_unavailable" for note in diag)
    disabled_diag = run_sdk_async(exercise(None, True))
    assert any(note["reason"] == "choice_unavailable" for note in disabled_diag)


def _tool_stream_chunks(calls, *, finish="tool_calls", model="fixture-model"):
    """Build realistic multi-chunk OpenAI streaming tool-call SSE payloads."""
    chunks = []
    for idx, (tc_id, name, args_obj) in enumerate(calls):
        raw = json.dumps(args_obj)
        mid = max(1, len(raw) // 2)
        chunks.append({
            "id": "stream-tc", "object": "chat.completion.chunk", "created": 0, "model": model,
            "choices": [{"index": 0, "delta": {
                "role": "assistant" if idx == 0 else None,
                "tool_calls": [{"index": idx, "id": tc_id, "type": "function",
                                "function": {"name": name, "arguments": ""}}],
            }, "finish_reason": None}],
        })
        chunks.append({
            "id": "stream-tc", "object": "chat.completion.chunk", "created": 0, "model": model,
            "choices": [{"index": 0, "delta": {
                "tool_calls": [{"index": idx, "function": {"arguments": raw[:mid]}}],
            }, "finish_reason": None}],
        })
        chunks.append({
            "id": "stream-tc", "object": "chat.completion.chunk", "created": 0, "model": model,
            "choices": [{"index": 0, "delta": {
                "tool_calls": [{"index": idx, "function": {"arguments": raw[mid:]}}],
            }, "finish_reason": None}],
        })
    chunks.append({
        "id": "stream-tc", "object": "chat.completion.chunk", "created": 0, "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
    })
    return chunks


class AsyncChunkFrames(httpx2.AsyncByteStream):
    def __init__(self, chunks):
        self.reads = self.closes = 0
        self.frames = [("data: " + json.dumps(c) + "\n\n").encode() for c in chunks]
        self.frames.append(b"data: [DONE]\n\n")

    async def __aiter__(self):
        while self.frames:
            self.reads += 1
            yield self.frames.pop(0)

    async def aclose(self):
        self.closes += 1


class SyncChunkFrames(httpx2.SyncByteStream):
    def __init__(self, chunks):
        self.reads = self.closes = 0
        self.frames = [("data: " + json.dumps(c) + "\n\n").encode() for c in chunks]
        self.frames.append(b"data: [DONE]\n\n")

    def __iter__(self):
        while self.frames:
            self.reads += 1
            yield self.frames.pop(0)

    def close(self):
        self.closes += 1


@pytest.mark.parametrize("mode", ["tool_calls", "delta_backfill", "two_arg_id", "drop_second"])
def test_async_streaming_tool_calls_modes_backfill_hint_and_decision_gate(tmp_path, run_sdk_async, mode):
    from evidattice import AgentRecorder as TopAgentRecorder, assert_evidence, inspect as ev_inspect

    stream_specs = [("call_alpha", "echo", {"text": "alpha"}), ("call_beta", "echo", {"text": "beta"})]
    final_reply = {"id": "final", "object": "chat.completion", "created": 0, "model": "fixture-model",
                   "choices": [{"index": 0, "message": {"role": "assistant", "content": "all done"}, "finish_reason": "stop"}]}

    async def run(path):
        frames = AsyncChunkFrames(_tool_stream_chunks(stream_specs))
        call_num = 0
        observed = []

        async def provider(request):
            nonlocal call_num
            call_num += 1
            if call_num == 1:
                return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=frames)
            return httpx2.Response(200, json=final_reply)

        with TopAgentRecorder(path, strict=True) as rec:
            conv = rec.conversation("stream-tools")
            async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                    http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
                async with Client(echo_server(observed)) as native:
                    tools = rec.mcp(native)
                    with conv.turn("Stream two tool calls"):
                        await tools.list_tools()
                        messages = [{"role": "user", "content": "Stream two tool calls"}]
                        with conv.model_call({"model": "fixture-model", "messages": messages, "stream": True},
                                             create=model.chat.completions.create) as call:
                            stream = await call.create()
                            assert frames.reads == 0, "Streaming must remain lazy with zero prefetching."
                            assert call.tool_calls == ()
                            deltas = {}
                            async for chunk in stream:
                                for tc in (chunk.choices[0].delta.tool_calls or ()):
                                    if tc.id:
                                        deltas[tc.index] = tc
                                if frames.reads == 1 and mode == "delta_backfill":
                                    # Invoking call.choice before the finishing chunk emits a stream-consumption hint.
                                    early_choice = call.choice(deltas[0])
                                    assert early_choice.receipt is None
                                    assert any("stream" in note["hint"].lower() for note in rec.diagnostics)
                                    assert frames.reads == 1

                        assert len(call.tool_calls) == 2
                        assert [(tc.id, tc.name, tc.arguments, tc.arguments_raw) for tc in call.tool_calls] == [
                            ("call_alpha", "echo", {"text": "alpha"}, '{"text": "alpha"}'),
                            ("call_beta", "echo", {"text": "beta"}, '{"text": "beta"}'),
                        ]
                        assistant_msg = {
                            "role": "assistant", "content": None,
                            "tool_calls": [
                                {"id": tc.id, "type": "function",
                                 "function": {"name": tc.name, "arguments": tc.arguments_raw}}
                                for tc in call.tool_calls
                            ],
                        }
                        messages.append(assistant_msg)
                        selected_indices = [0] if mode == "drop_second" else [0, 1]
                        for idx in selected_indices:
                            tc = call.tool_calls[idx]
                            if mode == "tool_calls" or mode == "drop_second":
                                chosen = call.choice(tc)
                            elif mode == "delta_backfill":
                                delta = deltas[idx]
                                assert delta.function.arguments == ""
                                chosen = call.choice(delta)
                            else:
                                chosen = call.choice(tc.name, tc.arguments, tool_call_id=tc.id)
                            assert chosen.name == "echo"
                            assert chosen.arguments == tc.arguments
                            with chosen.run() as attempt:
                                res = await tools.call_tool(chosen.name, chosen.arguments)
                            messages.append(attempt.answer_mcp(res))
                        with conv.model_call({"model": "fixture-model", "messages": messages},
                                             create=model.chat.completions.create) as followup:
                            assert (await followup.create()).id == "final"

    path = tmp_path / f"stream-{mode}.sqlite"
    run_sdk_async(run(path))
    explained = ev_inspect.explain(path)
    assert explained["ok"] and explained["data"]["flags"]["forwarded_change"] is False
    if mode == "drop_second":
        with pytest.raises(AssertionError, match="decision_accountability"):
            assert_evidence(path)
    else:
        gate = assert_evidence(path)
        assert gate["data"]["status"] == "pass"


def test_sync_streaming_openai_and_async_sync_anyllm_tool_calls(tmp_path, run_sdk_async, monkeypatch):
    import importlib.util
    import sys
    import types as py_types
    import openai as openai_mod
    from openai import OpenAI
    from openai.types.chat import ChatCompletion, ChatCompletionChunk
    from evidattice import AgentRecorder as TopAgentRecorder, assert_evidence, inspect as ev_inspect

    final_reply = {"id": "final", "object": "chat.completion", "created": 0, "model": "fixture-model",
                   "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]}

    # 1. Sync OpenAI streaming tool call via call.tool_calls, delta backfill, and 2-arg tool_call_id=.
    for mode in ("tool_calls", "delta_backfill", "two_arg_id"):
        frames = SyncChunkFrames(_tool_stream_chunks([("call_sync", "echo", {"text": "sync-ok"})]))
        req_count = 0

        def provider(request):
            nonlocal req_count
            req_count += 1
            if req_count == 1:
                return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=frames)
            return httpx2.Response(200, json=final_reply)

        sync_path = tmp_path / f"sync-stream-{mode}.sqlite"
        with TopAgentRecorder(sync_path, strict=True) as rec:
            conv = rec.conversation("sync-stream-tc")
            with OpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                        http_client=httpx2.Client(transport=httpx2.MockTransport(provider), trust_env=False)) as client:
                with conv.turn("Sync stream tool call"):
                    messages = [{"role": "user", "content": "Sync stream tool call"}]
                    with conv.model_call({"model": "fixture-model", "messages": messages, "stream": True},
                                         create=client.chat.completions.create) as call:
                        stream = call.create()
                        assert frames.reads == 0
                        first_delta = None
                        for chunk in stream:
                            if chunk.choices[0].delta.tool_calls and first_delta is None:
                                first_delta = chunk.choices[0].delta.tool_calls[0]
                    tc, = call.tool_calls
                    assert (tc.id, tc.name, tc.arguments) == ("call_sync", "echo", {"text": "sync-ok"})
                    if mode == "tool_calls":
                        chosen = call.choice(tc)
                    elif mode == "delta_backfill":
                        # Also verify missing name backfill on delta dict with partial args.
                        chosen = call.choice({"id": "call_sync", "function": {"name": "", "arguments": '{"text":'}})
                    else:
                        chosen = call.choice("echo", {"text": "sync-ok"}, tool_call_id="call_sync")
                    assert chosen.name == "echo" and chosen.arguments == {"text": "sync-ok"}
                    with chosen.run(local=True) as attempt:
                        out = attempt.call(lambda: "sync-ok")
                    msg = attempt.answer({"role": "tool", "tool_call_id": tc.id, "content": out})
                    messages += [
                        {"role": "assistant", "content": None, "tool_calls": [
                            {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments_raw}}
                        ]},
                        dict(msg),
                    ]
                    with conv.model_call({"model": "fixture-model", "messages": messages},
                                         create=client.chat.completions.create) as followup:
                        assert followup.create().id == "final"
        assert ev_inspect.explain(sync_path)["data"]["flags"]["forwarded_change"] is False
        assert assert_evidence(sync_path)["data"]["status"] == "pass"

    # 2. Async and sync AnyLLM streaming tool calls (Ollama finish_reason='stop'), sync without openai.Stream.
    stubbed = "any_llm" not in sys.modules and importlib.util.find_spec("any_llm") is None
    if stubbed:
        monkeypatch.setitem(sys.modules, "any_llm", py_types.ModuleType("any_llm"))
    try:
        raw_chunks = _tool_stream_chunks([("call_oll", "echo", {"text": "oll"})], finish="stop", model="ollama-model")
        chunk_models = [ChatCompletionChunk.model_validate(c) for c in raw_chunks]
        done_model = ChatCompletion.model_validate(final_reply)

        class _AsyncIter:
            def __init__(self, items):
                self._items = list(items)
            def __aiter__(self):
                return self
            async def __anext__(self):
                if not self._items:
                    raise StopAsyncIteration
                return self._items.pop(0)
            async def aclose(self):
                self._items.clear()

        async def acompletion(model, messages, *, stream=None, **kwargs):
            return _AsyncIter(chunk_models) if stream else done_model
        acompletion.__module__ = "any_llm.api"

        async def run_async_anyllm(path):
            with TopAgentRecorder(path, strict=True) as rec:
                conv = rec.conversation("async-anyllm-stream")
                with conv.turn("Stream ollama async"):
                    messages = [{"role": "user", "content": "Stream ollama async"}]
                    with conv.model_call({"model": "ollama-model", "messages": messages, "stream": True},
                                         create=acompletion) as call:
                        stream = await call.create()
                        async for _ in stream:
                            pass
                    tc, = call.tool_calls
                    assert (tc.id, tc.name, tc.arguments) == ("call_oll", "echo", {"text": "oll"})
                    chosen = call.choice(tc)
                    with chosen.run(local=True) as attempt:
                        out = attempt.call(lambda: "oll")
                    msg = attempt.answer({"role": "tool", "tool_call_id": tc.id, "content": out})
                    messages += [
                        {"role": "assistant", "content": None, "tool_calls": [
                            {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments_raw}}
                        ]},
                        dict(msg),
                    ]
                    with conv.model_call({"model": "ollama-model", "messages": messages, "stream": False},
                                         create=acompletion) as followup:
                        assert (await followup.create()) is done_model

        async_oll_path = tmp_path / "async-anyllm-stream.sqlite"
        run_sdk_async(run_async_anyllm(async_oll_path))
        assert ev_inspect.explain(async_oll_path)["data"]["flags"]["forwarded_change"] is False
        assert assert_evidence(async_oll_path)["data"]["status"] == "pass"

        # Sync AnyLLM streaming + non-streaming with openai.Stream deleted & session_label/timeout passed.
        monkeypatch.delattr(openai_mod, "Stream", raising=False)
        seen_sync = []

        def sync_completion(model, messages, *, stream=None, timeout=None, session_label=None, **kwargs):
            seen_sync.append({"stream": stream, "timeout": timeout, "session_label": session_label})
            if stream:
                return iter(chunk_models)
            return done_model
        sync_completion.__module__ = "any_llm.api"

        sync_oll_path = tmp_path / "sync-anyllm-stream.sqlite"
        with TopAgentRecorder(sync_oll_path, strict=True) as rec:
            conv = rec.conversation("sync-anyllm-stream")
            with conv.turn("Stream ollama sync", conditions={"variant": "sync-oll"}):
                messages = [{"role": "user", "content": "Stream ollama sync"}]
                with conv.model_call(
                    {"model": "ollama-model", "messages": messages, "stream": True,
                     "timeout": 9.5, "session_label": "hidden-label"},
                    create=sync_completion,
                ) as call:
                    stream = call.create()
                    for _ in stream:
                        pass
                assert call.evidence.losses == ()
                tc, = call.tool_calls
                assert (tc.id, tc.name, tc.arguments) == ("call_oll", "echo", {"text": "oll"})
                chosen = call.choice("echo", {"text": "oll"}, tool_call_id="call_oll")
                with chosen.run(local=True) as attempt:
                    out = attempt.call(lambda: "oll")
                msg = attempt.answer({"role": "tool", "tool_call_id": tc.id, "content": out})
                messages += [
                    {"role": "assistant", "content": None, "tool_calls": [
                        {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments_raw}}
                    ]},
                    dict(msg),
                ]
                with conv.model_call(
                    {"model": "ollama-model", "messages": messages, "stream": False,
                     "timeout": 9.5, "session_label": "hidden-label"},
                    create=sync_completion,
                ) as followup:
                    assert followup.create() is done_model
                    assert followup.evidence.losses == ()
        assert seen_sync == [
            {"stream": True, "timeout": 9.5, "session_label": "hidden-label"},
            {"stream": False, "timeout": 9.5, "session_label": "hidden-label"},
        ]
        assert ev_inspect.explain(sync_oll_path)["data"]["flags"]["forwarded_change"] is False
        assert assert_evidence(sync_oll_path)["data"]["status"] == "pass"
        with closing(sqlite3.connect(sync_oll_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            artifacts = {r["artifact_id"]: r["body_text"] for r in db.execute("SELECT artifact_id, body_text FROM artifacts")}
            reqs = db.execute("SELECT payload_ref FROM events WHERE kind='model.request'").fetchall()
            for req in reqs:
                manifest = json.loads(artifacts[req["payload_ref"]])
                template = json.loads(artifacts[manifest["template_ref"]])
                assert "session_label" not in template and "timeout" not in template
    finally:
        if stubbed:
            sys.modules.pop("evidattice.integrations.anyllm_ollama", None)


@pytest.mark.parametrize("order", ["anyllm_first", "openai_first"])
def test_mixed_sync_anyllm_and_streaming_openai_conditioned_turns_both_orders(tmp_path, run_sdk_async, monkeypatch, order):
    import hashlib
    from openai.types.chat import ChatCompletion
    from evidattice import AgentRecorder as TopAgentRecorder, assert_evidence, inspect as ev_inspect

    final_reply = {"id": "final", "object": "chat.completion", "created": 0, "model": "fixture-model",
                   "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}

    def sync_anyllm(model, messages, *, timeout=None, session_label=None, **kwargs):
        return ChatCompletion.model_validate(final_reply)
    sync_anyllm.__module__ = "any_llm.api"

    async def run(path):
        frames = AsyncChunkFrames(_tool_stream_chunks([("call_s", "echo", {"text": "streamed"})]))
        req_num = 0

        async def provider(request):
            nonlocal req_num
            req_num += 1
            if req_num == 1:
                return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=frames)
            return httpx2.Response(200, json=final_reply)

        with TopAgentRecorder(path, strict=True) as rec:
            conv = rec.conversation("mixed-cond")
            async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                    http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
                def do_anyllm():
                    with conv.turn("Direct AnyLLM", conditions={"variant": "A"}):
                        with conv.model_call(
                            {"model": "ollama-model", "messages": [{"role": "user", "content": "hi"}],
                             "timeout": 5, "session_label": "lbl-a"},
                            create=sync_anyllm,
                        ) as call:
                            call.create()

                async def do_openai():
                    with conv.turn("Streamed OpenAI", conditions={"variant": "B"}):
                        messages = [{"role": "user", "content": "run tool"}]
                        with conv.model_call(
                            {"model": "fixture-model", "messages": messages, "stream": True},
                            create=model.chat.completions.create,
                        ) as call:
                            stream = await call.create()
                            async for _ in stream:
                                pass
                        tc, = call.tool_calls
                        chosen = call.choice(tc)
                        with chosen.run(local=True) as att:
                            out = att.call(lambda: "streamed")
                        msg = att.answer({"role": "tool", "tool_call_id": tc.id, "content": out})
                        messages += [
                            {"role": "assistant", "content": None, "tool_calls": [
                                {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments_raw}}
                            ]},
                            dict(msg),
                        ]
                        with conv.model_call({"model": "fixture-model", "messages": messages},
                                             create=model.chat.completions.create) as follow:
                            await follow.create()

                if order == "anyllm_first":
                    do_anyllm()
                    await do_openai()
                else:
                    await do_openai()
                    do_anyllm()

    path = tmp_path / f"mixed-{order}.sqlite"
    run_sdk_async(run(path))
    assert assert_evidence(path)["data"]["status"] == "pass"
    key_a = hashlib.sha256(b'{"variant":"A"}').hexdigest()
    key_b = hashlib.sha256(b'{"variant":"B"}').hexdigest()
    turns_a = ev_inspect.find_turns(path, filters={"condition_key": key_a})["data"]["items"]
    turns_b = ev_inspect.find_turns(path, filters={"condition_key": key_b})["data"]["items"]
    assert len(turns_a) == 1 and turns_a[0]["turn"]["conditions"] == {"variant": "A"}
    assert len(turns_b) == 1 and turns_b[0]["turn"]["conditions"] == {"variant": "B"}
    assert turns_b[0]["flags"]["forwarded_change"] is False
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        artifacts = {r["artifact_id"]: r["body_text"] for r in db.execute("SELECT artifact_id, body_text FROM artifacts")}
        for row in db.execute("SELECT payload_ref FROM events WHERE kind='model.request'"):
            manifest = json.loads(artifacts[row["payload_ref"]])
            template = json.loads(artifacts[manifest["template_ref"]])
            assert "session_label" not in template and "timeout" not in template


def test_top_level_exports_choice_to_answer_mcp_pipeline(tmp_path, run_sdk_async):
    from evidattice import AgentRecorder as TopAgentRecorder, assert_evidence

    final_reply = {"id": "final", "object": "chat.completion", "created": 0, "model": "fixture-model",
                   "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]}

    async def exercise(case):
        async def listing(context, params):
            return mcp_types.ListToolsResult(tools=[mcp_types.Tool(
                name="echo", input_schema={"type": "object", "properties": {"text": {"type": "string"}}}
            )])

        async def calling(context, params):
            if case == "single":
                blocks = [mcp_types.TextContent(type="text", text="only")]
            else:
                blocks = [mcp_types.TextContent(type="text", text="part1"),
                          mcp_types.TextContent(type="text", text="part2")]
            return mcp_types.CallToolResult(content=blocks, is_error=False)

        frames = AsyncChunkFrames(_tool_stream_chunks([("call_pipe", "echo", {"text": case})]))
        req_count = 0
        sent = []

        async def provider(request):
            nonlocal req_count
            req_count += 1
            sent.append(json.loads(request.content))
            if req_count == 1:
                return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=frames)
            return httpx2.Response(200, json=final_reply)

        path = tmp_path / f"pipe-{case}.sqlite"
        server = Server("pipe-mcp", on_list_tools=listing, on_call_tool=calling)
        with TopAgentRecorder(path, strict=True) as rec:
            conv = rec.conversation("pipe")
            async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                    http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
                async with Client(server) as native:
                    tools = rec.mcp(native)
                    with conv.turn(f"case-{case}"):
                        await tools.list_tools()
                        messages = [{"role": "user", "content": f"case-{case}"}]
                        with conv.model_call({"model": "fixture-model", "messages": messages, "stream": True},
                                             create=model.chat.completions.create) as call:
                            stream = await call.create()
                            async for _ in stream:
                                pass
                        tc, = call.tool_calls
                        chosen = call.choice(tc)
                        with chosen.run() as attempt:
                            result = await tools.call_tool(tc.name, tc.arguments)
                        if case == "transformed":
                            msg = chosen.answer_mcp(result, transform=lambda xs: "+".join(xs))
                        else:
                            msg = attempt.answer_mcp(result)
                        messages += [
                            {"role": "assistant", "content": None, "tool_calls": [
                                {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": tc.arguments_raw}}
                            ]},
                            dict(msg),
                        ]
                        with conv.model_call({"model": "fixture-model", "messages": messages},
                                             create=model.chat.completions.create) as follow:
                            await follow.create()
        return path, sent

    for case, expected_content in (
        ("single", "only"),
        ("multiple", [{"type": "text", "text": "part1"}, {"type": "text", "text": "part2"}]),
        ("transformed", "part1+part2"),
    ):
        path, sent = run_sdk_async(exercise(case))
        assert sent[1]["messages"][-1] == {
            "role": "tool", "tool_call_id": "call_pipe", "content": expected_content,
        }
        gate = assert_evidence(path)
        assert gate["data"]["status"] == "pass"
        witness, = gate["data"]["answer_witnesses"]
        assert witness["origin"] == "mcp"
        assert witness["preparation"] == ("matches" if case == "transformed" else "unknown")


def test_two_arg_tool_call_id_ambiguity_and_validation(tmp_path, run_sdk_async):
    duplicate_completion = {
        "id": "dup", "object": "chat.completion", "created": 0, "model": "fixture-model",
        "choices": [{
            "index": 0, "finish_reason": "tool_calls",
            "message": {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_dup", "type": "function", "function": {"name": "echo", "arguments": '{"text": "a"}'}},
                {"id": "call_dup", "type": "function", "function": {"name": "echo", "arguments": '{"text": "b"}'}},
                {"id": "call_unique", "type": "function", "function": {"name": "echo", "arguments": '{"text": "u"}'}},
            ]},
        }],
    }

    async def exercise():
        async def provider(request):
            return httpx2.Response(200, json=duplicate_completion)

        with AgentRecorder(tmp_path / "dup-2arg.sqlite", strict=True) as rec:
            conv = rec.conversation("dup-2arg")
            async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                    http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
                with conv.turn("Duplicate IDs"):
                    with conv.model_call({"model": "fixture-model", "messages": []},
                                         create=model.chat.completions.create) as call:
                        await call.create()
                    # Non-streaming ModelDecision & call.tool_calls expose assembled metadata.
                    assert [(d.id, d.name, d.arguments_raw, d.arguments) for d in call.tool_calls] == [
                        ("call_dup", "echo", '{"text": "a"}', {"text": "a"}),
                        ("call_dup", "echo", '{"text": "b"}', {"text": "b"}),
                        ("call_unique", "echo", '{"text": "u"}', {"text": "u"}),
                    ]
                    assert call.choice(call.tool_calls[0]).receipt is call.tool_calls[0].receipt
                    assert call.choice(call.tool_calls[1]).receipt is call.tool_calls[1].receipt
                    # Unique tool_call_id works on 2-arg call.choice.
                    ok = call.choice("echo", {"text": "u"}, tool_call_id="call_unique")
                    assert ok.receipt is not None
                    # Duplicate tool_call_id raises IntegrationError in strict mode.
                    with pytest.raises(IntegrationError, match="choice_unavailable"):
                        call.choice("echo", {"text": "a"}, tool_call_id="call_dup")
                    # Explicit indices disambiguate duplicate tool_call_id cleanly.
                    disambig = call.choice("echo", {"text": "b"}, choice_index=0, tool_index=1, tool_call_id="call_dup")
                    assert disambig.receipt is not None
                    # Invalid empty/non-str tool_call_id fails in strict mode.
                    for bad in ("", 7, True):
                        with pytest.raises(IntegrationError, match="choice_unavailable"):
                            call.choice("echo", {"text": "a"}, tool_call_id=bad)

    run_sdk_async(exercise())


def test_awaitable_factory_create_streaming_losses_refuse_and_autobind_interaction(tmp_path, run_sdk_async):
    from evidattice import assert_evidence, inspect as ev_inspect

    final_reply = {"id": "final", "object": "chat.completion", "created": 0, "model": "fixture-model",
                   "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}]}

    # 1. Sync lambda returning an Awaitable emitting two tool calls: call 1 answered, call 2 refused.
    async def run_awaitable_and_refuse(path, *, stream_first=False, add_unbound_collision=False):
        specs = [("call_alpha", "echo", {"text": "alpha"}), ("call_beta", "echo", {"text": "beta"})]
        frames = AsyncChunkFrames(_tool_stream_chunks(specs))
        req_num = 0

        async def provider(request):
            nonlocal req_num
            req_num += 1
            if req_num == 1:
                if stream_first:
                    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=frames)
                return httpx2.Response(200, json=COMPLETION)
            return httpx2.Response(200, json=final_reply)

        with AgentRecorder(path, strict=True) as rec:
            conv = rec.conversation("awaitable-refuse")
            async with AsyncOpenAI(api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                    http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False)) as model:
                with conv.turn("Answer one, refuse the other"):
                    messages = [{"role": "user", "content": "Run alpha, refuse beta"}]
                    payload = {"model": "fixture-model", "messages": messages}
                    if stream_first:
                        payload["stream"] = True
                    # Plain sync lambda returning an Awaitable (not an async def).
                    with conv.model_call(
                        payload,
                        create=lambda **kw: model.chat.completions.create(**kw),
                    ) as call:
                        if stream_first:
                            stream = await call.create()
                            async for _ in stream:
                                pass
                        else:
                            resp = await call.create()
                            assert resp.id == "completion"

                    tcs = [tc for tc in call.tool_calls if tc.choice_index == 0]
                    assert len(tcs) == 2
                    chosen_1 = call.choice(tcs[0])
                    chosen_2 = call.choice(tcs[1])
                    assert chosen_1.name == "echo" and chosen_1.arguments == {"text": "alpha"}
                    assert chosen_2.name == "echo" and chosen_2.arguments == {"text": "beta"}

                    # Refuse all unselected alternative-choice decisions too if non-streaming (choice_index=1).
                    for extra_tc in call.tool_calls:
                        if extra_tc.choice_index != 0:
                            r = call.choice(extra_tc).refuse()
                            assert r is not None and r.status == "accepted"

                    with chosen_1.run(local=True) as attempt:
                        out = attempt.call(lambda: "alpha")
                    bound_msg = attempt.answer({"role": "tool", "tool_call_id": tcs[0].id, "content": out})
                    refused_receipt = chosen_2.refuse()
                    assert refused_receipt is not None and refused_receipt.status == "accepted"

                    messages.append({
                        "role": "assistant", "content": None,
                        "tool_calls": [
                            {"id": tc.id, "type": "function",
                             "function": {"name": tc.name, "arguments": tc.arguments_raw}}
                            for tc in tcs
                        ],
                    })
                    messages.append(bound_msg)
                    if add_unbound_collision:
                        messages.append({"role": "tool", "tool_call_id": tcs[0].id, "content": "different-unbound"})

                    with conv.model_call(
                        {"model": "fixture-model", "messages": messages},
                        create=lambda **kw: model.chat.completions.create(**kw),
                    ) as followup:
                        done = await followup.create()
                        assert done.id == "final"

    for stream_first in (False, True):
        ok_path = tmp_path / f"awaitable-refuse-{stream_first}.sqlite"
        run_sdk_async(run_awaitable_and_refuse(ok_path, stream_first=stream_first))
        assert assert_evidence(ok_path)["data"]["status"] == "pass"
        assert ev_inspect.explain(ok_path)["data"]["flags"]["forwarded_change"] is False

    coll_path = tmp_path / "awaitable-refuse-collision.sqlite"
    run_sdk_async(run_awaitable_and_refuse(coll_path, stream_first=False, add_unbound_collision=True))
    events, links = persisted(coll_path)
    last_req = [e for e in events if e["kind"] == "model.request"][-1]
    assert last_req["details"]["unresolved_answers"] == [
        {"pointer": "/messages/3/content", "reason": "binding_conflict"},
    ]
    assert len([link for link in links if link["relation"] == "answers"]) == 1

    # 2. Closeable async iterator returned by awaitable lambda + native model loss diagnostic forwarding.
    from openai.types.chat import ChatCompletion, ChatCompletionChunk

    chunk_models = [ChatCompletionChunk.model_validate(c)
                    for c in _tool_stream_chunks([("call_it", "echo", {"text": "ok"})])]

    class _CloseableIter:
        def __init__(self, items):
            self._items = list(items)
            self.closed = False
        def __aiter__(self):
            return self
        async def __anext__(self):
            if not self._items:
                raise StopAsyncIteration
            return self._items.pop(0)
        async def aclose(self):
            self.closed = True

    async def _make_iter(**kw):
        return _CloseableIter(chunk_models)

    async def _empty_choices(**kw):
        return ChatCompletion.model_validate({
            "id": "empty", "object": "chat.completion", "created": 0,
            "model": "fixture-model", "choices": [],
        })

    async def run_iter_and_loss(path):
        with AgentRecorder(path, strict=True) as rec:
            conv = rec.conversation("iter-loss")
            with conv.turn("stream and empty choices"):
                with conv.model_call(
                    {"model": "fixture-model", "messages": [{"role": "user", "content": "hi"}], "stream": True},
                    create=lambda **kw: _make_iter(**kw),
                ) as s_call:
                    stream = await s_call.create()
                    async with stream:
                        async for _ in stream:
                            pass
                assert len(s_call.tool_calls) == 1 and s_call.tool_calls[0].id == "call_it"
                assert s_call.choice(s_call.tool_calls[0]).defer().status == "accepted"

                with conv.model_call(
                    {"model": "fixture-model", "messages": [{"role": "user", "content": "empty"}]},
                    create=lambda **kw: _empty_choices(**kw),
                ) as e_call:
                    await e_call.create()
                assert e_call.evidence.losses == ("empty_choices",)
            assert any(note["reason"] == "capture_unavailable" for note in rec.diagnostics)

    iter_path = tmp_path / "awaitable-iter-loss.sqlite"
    run_sdk_async(run_iter_and_loss(iter_path))
    iter_events, _ = persisted(iter_path)
    responses = [e for e in iter_events if e["kind"] == "model.response"]
    assert [r["state"] for r in responses] == ["complete", "partial"]


def test_async_anyllm_stream_context_manager_close_usage_and_strict_stubs(tmp_path, run_sdk_async, monkeypatch):
    import importlib.util
    from pathlib import Path
    import subprocess
    import sys
    import types as py_types
    from openai.types.chat import ChatCompletion, ChatCompletionChunk

    stubbed = "any_llm" not in sys.modules and importlib.util.find_spec("any_llm") is None
    if stubbed:
        monkeypatch.setitem(sys.modules, "any_llm", py_types.ModuleType("any_llm"))
    try:
        from evidattice.integrations import anyllm_ollama

        class _NativeAsyncIter:
            def __init__(self, items):
                self._items = list(items)
                self.closes = 0
            def __aiter__(self):
                return self
            async def __anext__(self):
                if not self._items:
                    raise StopAsyncIteration
                return self._items.pop(0)
            async def aclose(self):
                self.closes += 1

        chunk_a = ChatCompletionChunk.model_validate({
            "id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "ollama-model",
            "choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}],
        })
        chunk_b = ChatCompletionChunk.model_validate({
            "id": "c2", "object": "chat.completion.chunk", "created": 0, "model": "ollama-model",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        })
        usage_reply = ChatCompletion.model_validate({
            "id": "u1", "object": "chat.completion", "created": 0, "model": "ollama-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15,
                      "prompt_tokens_details": {"cached_tokens": 3}},
        })

        async def exercise():
            # Invalid record_usage raises ValueError.
            bad_rec = Recorder(tmp_path / "bad-usage.sqlite", capture="content",
                               coverage={"producers": {"model": "m", "host": "h", "mcp": None}})
            try:
                async def dummy(model, messages, *, stream=None, **kwargs):
                    return usage_reply
                for bad_val in (1, None, "yes"):
                    with pytest.raises(ValueError, match="record_usage must be a boolean"):
                        anyllm_ollama.wrap_model(bad_rec, dummy, instance_id="ollama", record_usage=bad_val)
            finally:
                bad_rec.close()

            # async with (partial, error, cancelled), close(), and record_usage=True through AgentRecorder.
            created_iters = []

            async def acompletion(model, messages, *, stream=None, **kwargs):
                if stream:
                    it = _NativeAsyncIter([chunk_a, chunk_b])
                    created_iters.append(it)
                    return it
                return usage_reply

            acompletion.__module__ = "any_llm.api"

            path = tmp_path / "anyllm-parity.sqlite"
            with AgentRecorder(path, strict=True) as rec:
                conv = rec.conversation("anyllm-parity")
                with conv.turn("parity"):
                    # 1. close() alias records partial.
                    with conv.model_call({"model": "ollama-model", "messages": [], "stream": True},
                                         create=acompletion) as c1:
                        s1 = await c1.create()
                        await s1.__anext__()
                        await s1.close()
                    # 2. async with raising RuntimeError records error.
                    with pytest.raises(RuntimeError, match="host-boom"):
                        with conv.model_call({"model": "ollama-model", "messages": [], "stream": True},
                                             create=acompletion) as c2:
                            async with await c2.create() as s2:
                                await s2.__anext__()
                                raise RuntimeError("host-boom")
                    # 3. async with raising CancelledError records cancelled.
                    with pytest.raises(asyncio.CancelledError):
                        with conv.model_call({"model": "ollama-model", "messages": [], "stream": True},
                                             create=acompletion) as c3:
                            async with await c3.create() as s3:
                                await s3.__anext__()
                                raise asyncio.CancelledError("stop")
                    # 4. record_usage=True records normalized usage on model.response.
                    with conv.model_call({"model": "ollama-model", "messages": [], "stream": False,
                                          "api_key": "sk-never-store"},
                                         create=acompletion, record_usage=True) as c4:
                        res = await c4.create()
                        assert res is usage_reply
            assert all(it.closes == 1 for it in created_iters)
            return path

        path = run_sdk_async(exercise())
        events, _ = persisted(path)
        responses = [e for e in events if e["kind"] == "model.response"]
        assert [r["state"] for r in responses] == ["partial", "error", "cancelled", "complete"]
        assert responses[-1]["details"]["usage"] == {
            "prompt_tokens": 11, "cached_tokens": 3, "cache_write_tokens": None,
        }
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            all_bodies = [row[0] for row in db.execute("SELECT body_text FROM artifacts WHERE body_text IS NOT NULL")]
        assert all("sk-never-store" not in body for body in all_bodies)
    finally:
        if stubbed:
            sys.modules.pop("evidattice.integrations.anyllm_ollama", None)

    # Strict mypy check on easy.pyi _Choice.name/.arguments/.refuse()/.defer() overloads and _Model.done(tool_calls=).
    if importlib.util.find_spec("mypy") is not None:
        caller_file = tmp_path / "strict_caller.py"
        caller_file.write_text(
            "from typing import Any, TypedDict\n"
            "from evidattice._types import CaptureResult\n"
            "from evidattice.easy import AgentRecorder\n"
            "class ToolReply(TypedDict):\n"
            "    role: str\n"
            "    tool_call_id: str\n"
            "    content: str\n"
            "def check_stubs() -> None:\n"
            "    with AgentRecorder(None) as rec:\n"
            "        conv = rec.conversation('typed')\n"
            "        with conv.turn('t'):\n"
            "            with conv.model_call({'messages': []}) as call:\n"
            "                done_val: dict[str, str] = call.done({'ok': '1'}, tool_calls=[{'name': 'echo', 'arguments': {}}])\n"
            "            ch = conv.host_call('echo', {'x': 1})\n"
            "            name: str | None = ch.name\n"
            "            args: object = ch.arguments\n"
            "            r1: CaptureResult | None = ch.refuse()\n"
            "            r2: CaptureResult | None = ch.defer()\n"
            "            s1: dict[str, Any] = ch.refuse('Blocked', tool_call_id='tc1', prepared=True)\n"
            "            s2: dict[str, Any] = ch.defer('Later', key='k1')\n"
            "            msg: ToolReply = {'role': 'tool', 'tool_call_id': 'tc2', 'content': 'No'}\n"
            "            d1: ToolReply = ch.refuse(msg)\n"
            "            d2: ToolReply = ch.defer(msg, prepared=False)\n"
            "            _ = (done_val, name, args, r1, r2, s1, s2, d1, d2)\n",
            encoding="utf-8",
        )
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        completed = subprocess.run(
            [sys.executable, "-B", "-m", "mypy", "--strict", "--follow-imports=silent",
             "--no-incremental", "--cache-dir", str(tmp_path / "mypy-cache"), str(caller_file)],
            cwd=tmp_path,
            env={**__import__("os").environ, "MYPYPATH": src_dir, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True, text=True, timeout=60,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr


def test_mcp_structured_content_answer_mcp_and_competing_refusal_fail(tmp_path, run_sdk_async):
    from evidattice import assert_evidence, inspect as ev_inspect

    async def run_mcp_structured(path, *, order="mcp_first", competing_mode=None):
        async def listing(context, params):
            return mcp_types.ListToolsResult(tools=[
                mcp_types.Tool(
                    name="weather",
                    input_schema={"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
                ),
                mcp_types.Tool(
                    name="purge",
                    input_schema={"type": "object", "properties": {"all": {"type": "boolean"}}},
                ),
            ])

        async def calling(context, params):
            if params.name == "weather":
                return mcp_types.CallToolResult(
                    content=[mcp_types.TextContent(type="text", text='{"temp": 22}')],
                    structured_content={"temp": 22},
                    is_error=False,
                )
            return mcp_types.CallToolResult(
                content=[mcp_types.TextContent(type="text", text="purged")],
                is_error=False,
            )

        responses = [
            {
                "id": "cmpl-1", "object": "chat.completion", "created": 0, "model": "fixture-model",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant", "content": None,
                        "tool_calls": [
                            {"id": "call_weather", "type": "function",
                             "function": {"name": "weather", "arguments": '{"city": "Paris"}'}},
                            {"id": "call_purge", "type": "function",
                             "function": {"name": "purge", "arguments": '{"all": true}'}},
                        ],
                    },
                    "finish_reason": "tool_calls",
                }],
            },
            {
                "id": "cmpl-2", "object": "chat.completion", "created": 0, "model": "fixture-model",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "Paris is 22C; purge refused."},
                    "finish_reason": "stop",
                }],
            },
        ]

        async def provider(request):
            return httpx2.Response(200, json=responses.pop(0))

        server = Server("mcp-structured-test", on_list_tools=listing, on_call_tool=calling)
        rec = AgentRecorder(path, strict=competing_mode is None).start()
        try:
            async with AsyncOpenAI(
                api_key="fixture-only", base_url="https://fixture.invalid/v1", max_retries=0,
                http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(provider), trust_env=False),
            ) as model:
                async with Client(server) as native:
                    tools = rec.mcp(native)
                    conv = rec.conversation("structured-mcp")
                    with conv.turn("Weather and purge"):
                        messages = [{"role": "user", "content": "Weather in Paris and purge"}]
                        with conv.model_call(
                            {"model": "fixture-model", "messages": messages},
                            create=model.chat.completions.create,
                        ) as call:
                            resp = await call.create()
                        messages.append(resp.choices[0].message.to_dict(mode="json", use_api_names=True, exclude_unset=True))
                        ch_w, ch_p = call.choice(call.tool_calls[0]), call.choice(call.tool_calls[1])

                        async def do_weather():
                            with ch_w.run() as att:
                                res = await tools.call_tool("weather", {"city": "Paris"})
                            return att.answer_mcp(res)

                        async def do_purge():
                            if competing_mode == "refuse_then_mcp":
                                m = ch_p.refuse("Purge refused")
                                with ch_p.run():
                                    await tools.call_tool("purge", {"all": True})
                                return m
                            if competing_mode == "mcp_then_refuse":
                                with ch_p.run():
                                    await tools.call_tool("purge", {"all": True})
                                return ch_p.refuse("Purge refused")
                            if competing_mode == "propagated":
                                m = ch_p.refuse("Purge refused")
                                start = rec._recorder.start_operation(
                                    scope=rec._recorder.capture_scope(), client_id="tools",
                                    method="tools/call", name="purge", arguments={"all": True},
                                    link_basis="propagated", decision_id=ch_p.receipt.decision_id,
                                )
                                assert start.status == "accepted"
                                assert rec._recorder.finish_operation(
                                    start.ticket, status="ok", result="purged", text_paths=[""],
                                ).status == "accepted"
                                return m
                            return ch_p.refuse("Purge refused")

                        if order == "mcp_first":
                            m_w = await do_weather()
                            m_p = await do_purge()
                            messages.extend([dict(m_w), dict(m_p)])
                        else:
                            m_p = await do_purge()
                            m_w = await do_weather()
                            messages.extend([dict(m_p), dict(m_w)])

                        with conv.model_call(
                            {"model": "fixture-model", "messages": messages},
                            create=model.chat.completions.create,
                        ) as followup:
                            await followup.create()
        finally:
            await rec.aclose()
        return rec

    for order in ("mcp_first", "refuse_first"):
        ok_path = tmp_path / f"structured-ok-{order}.sqlite"
        rec_ok = run_sdk_async(run_mcp_structured(ok_path, order=order))
        res_ok = assert_evidence(rec_ok)
        assert res_ok["data"]["status"] == "pass"

    for mode in ("refuse_then_mcp", "mcp_then_refuse", "propagated"):
        bad_path = tmp_path / f"competing-{mode}.sqlite"
        rec_bad = run_sdk_async(run_mcp_structured(bad_path, competing_mode=mode))
        res_bad = ev_inspect.gate(bad_path)
        assert res_bad["ok"] and res_bad["data"]["status"] == "fail", (mode, res_bad)
        assert "tool_attribution" in res_bad["data"]["required_failures"]
        attr = next(item for item in res_bad["data"]["items"] if item["id"] == "tool_attribution")
        assert attr["witnesses"][0]["reason"] == "dispatch_execution_conflict"
        with pytest.raises(AssertionError, match="VERDICT: FAIL"):
            assert_evidence(rec_bad)


def test_agent_setup_recipe2_streaming_executes_live(tmp_path, monkeypatch):
    from .test_agent_guide import test_agent_setup_recipe2_streaming_executes_live as run_recipe2
    run_recipe2(tmp_path, monkeypatch)


def test_choice_idless_native_identity_explicit_tool_call_id_and_anyllm_strict_stubs(tmp_path, run_sdk_async):
    import importlib.util
    import os
    from pathlib import Path
    import subprocess
    import sys
    from types import SimpleNamespace
    from openai.types.chat import ChatCompletion, ChatCompletionChunk
    from evidattice import assert_evidence

    idless_chunk_1 = ChatCompletionChunk.model_validate({
        "id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "ollama-model",
        "choices": [{
            "index": 0,
            "delta": {"tool_calls": [{
                "index": 0, "type": "function",
                "function": {"name": "echo", "arguments": '{"text": "idless"}'},
            }]},
            "finish_reason": None,
        }],
    })
    idless_chunk_2_stop = ChatCompletionChunk.model_validate({
        "id": "c2", "object": "chat.completion.chunk", "created": 0, "model": "ollama-model",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    })
    idless_chunk_2_tools = ChatCompletionChunk.model_validate({
        "id": "c2t", "object": "chat.completion.chunk", "created": 0, "model": "fixture-model",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
    })
    final_completion = ChatCompletion.model_validate({
        "id": "done", "object": "chat.completion", "created": 0, "model": "ollama-model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "done"}, "finish_reason": "stop"}],
    })

    sentinel_response = object()

    class _SyncIterWithResponse:
        response = sentinel_response

        def __init__(self, items):
            self._items = list(items)

        def __iter__(self):
            return self

        def __next__(self):
            if not self._items:
                raise StopIteration
            return self._items.pop(0)

    class _AsyncIterWithResponse:
        response = sentinel_response

        def __init__(self, items):
            self._items = list(items)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._items:
                raise StopAsyncIteration
            return self._items.pop(0)

        async def aclose(self):
            return None

    def sync_anyllm(model, messages, *, stream=False, **kwargs):
        return _SyncIterWithResponse([idless_chunk_1, idless_chunk_2_stop]) if stream else final_completion

    sync_anyllm.__module__ = "any_llm.api"

    async def make_async_iter(**kwargs):
        return _AsyncIterWithResponse([idless_chunk_1, idless_chunk_2_tools])

    async def exercise():
        path = tmp_path / "idless-native.sqlite"
        with AgentRecorder(path, strict=True) as rec:
            conv = rec.conversation("idless")
            with conv.turn("match idless and preserve explicit tool_call_id"):
                # 1. Sync AnyLLM stream emitting an id-less ModelDecision -> identity match + adopt synth_1.
                with conv.model_call(
                    {"model": "ollama-model", "messages": [{"role": "user", "content": "hi"}], "stream": True},
                    create=sync_anyllm,
                ) as c1:
                    stream = c1.create()
                    assert stream.response is sentinel_response
                    for _ in stream:
                        pass
                tc1, = c1.tool_calls
                assert tc1.provider_ref is None
                ch1 = c1.choice(tc1, tool_call_id="synth_1")
                assert ch1.receipt is tc1.receipt
                m1 = ch1.refuse("Refused idless")
                assert m1 == {"role": "tool", "tool_call_id": "synth_1", "content": "Refused idless"}

                # 2. Awaitable factory returning closeable async iterator exposes .response.
                with conv.model_call(
                    {"model": "fixture-model", "messages": [{"role": "user", "content": "hi2"}, dict(m1)], "stream": True},
                    create=lambda **kw: make_async_iter(**kw),
                ) as c2:
                    astream = await c2.create()
                    assert astream.response is sentinel_response
                    async for _ in astream:
                        pass
                c2_tc, = c2.tool_calls
                m2 = c2.choice(c2_tc, tool_call_id="synth_2").refuse("Refused async idless")
                assert m2["tool_call_id"] == "synth_2"

                # 3. Explicit tool_call_id is preserved even when matching a decision that has provider_ref.
                with conv.model_call(
                    {"model": "fixture-model", "messages": [{"role": "user", "content": "hi3"}, dict(m2)]},
                    create=lambda **kw: ChatCompletion.model_validate(SINGLE_COMPLETION),
                ) as c3:
                    c3.create()
                tc3, = c3.tool_calls
                assert tc3.provider_ref == "call_alpha"
                m3 = c3.choice(tc3, tool_call_id="override_1").refuse("No 1")
                assert m3["tool_call_id"] == "override_1"

                with conv.model_call(
                    {"model": "fixture-model", "messages": [{"role": "user", "content": "hi4"}, dict(m3)]},
                    create=lambda **kw: ChatCompletion.model_validate(SINGLE_COMPLETION),
                ) as c4:
                    c4.create()
                m4 = c4.choice("echo", {"text": "alpha"}, choice_index=0, tool_index=0, tool_call_id="override_2").refuse("No 2")
                assert m4["tool_call_id"] == "override_2"

                with conv.model_call(
                    {"model": "fixture-model", "messages": [{"role": "user", "content": "hi5"}, dict(m4)]},
                    create=lambda **kw: final_completion,
                ) as c5:
                    c5.create()

        assert assert_evidence(path)["data"]["status"] == "pass"

    run_sdk_async(exercise())

    if importlib.util.find_spec("mypy") is not None:
        src_dir = str(Path(__file__).resolve().parents[1] / "src")
        env = {**os.environ, "MYPYPATH": src_dir, "PYTHONDONTWRITEBYTECODE": "1"}
        good_file = tmp_path / "anyllm_strict_ok.py"
        good_file.write_text(
            "from collections.abc import AsyncIterator, Awaitable, Iterator\n"
            "from typing import Any, Literal, overload\n"
            "from evidattice.easy import AgentRecorder\n"
            "class Chunk: pass\n"
            "class Reply: pass\n"
            "@overload\n"
            "def acompletion(*, model: str, messages: Any, stream: Literal[False] = False, **kw: Any) -> Awaitable[Reply]: ...\n"
            "@overload\n"
            "def acompletion(*, model: str, messages: Any, stream: Literal[True], **kw: Any) -> Awaitable[AsyncIterator[Chunk]]: ...\n"
            "def acompletion(*, model: str, messages: Any, stream: bool = False, **kw: Any) -> Any:\n"
            "    raise NotImplementedError\n"
            "@overload\n"
            "def completion(*, model: str, messages: Any, stream: Literal[False] = False, **kw: Any) -> Reply: ...\n"
            "@overload\n"
            "def completion(*, model: str, messages: Any, stream: Literal[True], **kw: Any) -> Iterator[Chunk]: ...\n"
            "def completion(*, model: str, messages: Any, stream: bool = False, **kw: Any) -> Any:\n"
            "    raise NotImplementedError\n"
            "async def check() -> None:\n"
            "    with AgentRecorder(None) as rec:\n"
            "        conv = rec.conversation('typed')\n"
            "        with conv.turn('t'):\n"
            "            with conv.model_call({'model': 'ollama:qwen', 'messages': [], 'stream': True, 'api_key': 'k', 'num_ctx': 2048, 'session_label': 's', 'reasoning_effort': 'low', 'store': False}, create=acompletion) as ca:\n"
            "                sa = await ca.create()\n"
            "                _ra = sa.response\n"
            "                async for ch_a in sa:\n"
            "                    _ca: Chunk = ch_a\n"
            "            with conv.model_call({'model': 'ollama:qwen', 'messages': [], 'stream': True, 'top_k': 40, 'min_p': 0.1}, create=completion) as cs:\n"
            "                ss = cs.create()\n"
            "                _rs = ss.response\n"
            "                for ch_s in ss:\n"
            "                    _cs: Chunk = ch_s\n"
            "            with conv.model_call({'messages': []}) as cm:\n"
            "                cm.done({'ok': True}, tool_calls=[{'name': 'x'}])\n"
            "                cm.done({'ok': True}, tool_calls=({'name': 'x'},))\n"
            "                cm.done({'ok': True}, tool_calls=None)\n"
            "            _ = (_ra, _rs)\n",
            encoding="utf-8",
        )
        bad_file = tmp_path / "anyllm_strict_bad.py"
        bad_file.write_text(
            "from evidattice.easy import AgentRecorder\n"
            "def check() -> None:\n"
            "    with AgentRecorder(None) as rec:\n"
            "        conv = rec.conversation('typed')\n"
            "        with conv.turn('t'):\n"
            "            with conv.model_call({'messages': []}) as cm:\n"
            "                cm.done({'ok': True}, tool_calls='invalid-str')\n",
            encoding="utf-8",
        )
        res_ok = subprocess.run(
            [sys.executable, "-B", "-m", "mypy", "--strict", "--follow-imports=silent",
             "--no-incremental", "--cache-dir", str(tmp_path / "mypy-ok"), str(good_file)],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
        )
        assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr
        res_bad = subprocess.run(
            [sys.executable, "-B", "-m", "mypy", "--strict", "--follow-imports=silent",
             "--no-incremental", "--cache-dir", str(tmp_path / "mypy-bad"), str(bad_file)],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
        )
        assert res_bad.returncode != 0 and "tool_calls" in (res_bad.stdout + res_bad.stderr)
