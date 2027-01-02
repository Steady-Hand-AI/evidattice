"""Complete-population gate controls over real recorder evidence.

SQL changes below are explicitly damaged reader inputs, not capture fixtures.
"""
from contextlib import closing, nullcontext
import json
import sqlite3
import subprocess
import sys

import pytest

from evidattice import Recorder, inspect


COVERAGE = {"producers": {"model": "test.model", "host": "test.host", "mcp": "test.mcp"}, "model_complete": True}
EXPECT = ["model", "host", "mcp"]
MINIMUM = {"turns": 1, "model_requests": 2, "model_responses": 2,
           "decisions": 1, "tool_calls": 1, "answer_occurrences": 1}


def observe(recorder, kind, payload, **facts):
    receipt = recorder.observe(kind, scope=recorder.capture_scope(), payload=payload, facts=facts)
    assert receipt.status == "accepted", receipt
    return receipt


def record(tmp_path, *, capture="content", prepared=False, submitted=None,
           comparisons=True, attribution="propagated", status="ok", count=1,
           bad_after=None, replay=False, discovery=False, reuse_result=False):
    path = tmp_path / "recording.sqlite"
    recorder = Recorder(path, capture=capture, coverage=COVERAGE, comparisons=comparisons,
                        limits={"ordinary_items": 10000, "ordinary_bytes": 64 * 1024 * 1024,
                                "completion_items": 1000, "completion_bytes": 8 * 1024 * 1024,
                                "committed_cache_items": 10000})
    run_id = recorder.capture_scope().run_id
    turns = []
    try:
        for index in range(count):
            with recorder.turn("A deterministic roundtrip"):
                first = observe(recorder, "model.request", {"messages": []}, messages=[])
                decision = observe(recorder, "model.tool_call", {}, name="answer", model_call_id=first.model_call_id)
                observe(recorder, "model.response", {}, model_call_id=first.model_call_id)
                if discovery:
                    listing = recorder.start_operation(scope=recorder.capture_scope(), client_id="test",
                                                       method="tools/list", arguments={})
                    assert listing.status == "accepted"
                    assert recorder.finish_operation(listing.ticket, status="ok", result={"tools": []}).status == "accepted"
                dispatch = recorder.dispatch(action="execute", name="answer", arguments={},
                                             decision_event_ids=[] if attribution == "host" else [decision.event_id]) if attribution in {"host", "dispatch"} else nullcontext()
                with dispatch:
                    start = recorder.start_operation(scope=recorder.capture_scope(), client_id="test",
                                                     method="tools/call", name="answer", arguments={},
                                                     link_basis="host_hook" if attribution in {"host", "dispatch"} else attribution,
                                                     decision_id=decision.decision_id if attribution in {"propagated", "dispatch"} else None)
                    assert start.status == "accepted", start
                    end = recorder.finish_operation(start.ticket, status=status, result="42", text_paths=[""])
                    assert end.status == "accepted", end
                prep = observe(recorder, "host.tool_result", "Tool result: 42",
                               sources=[{"event_id": end.event_id}], text_paths=[""]) if prepared else None
                text = submitted if submitted is not None else "Tool result: 42" if prepared else "42"
                if bad_after is not None and index >= bad_after:
                    text = "Changed text"
                message = {"role": "tool", "content": text}
                binding = {"bindings": [{"decision_event_id": decision.event_id, "pointer": "/content",
                                          "result_event_id": turns[0]["result"] if reuse_result and turns else end.event_id,
                                          "text_paths": [""]}]}
                witness = None
                if replay:
                    witness = observe(recorder, "model.request", {"messages": [{"role": "user", "content": "Context"}, message]},
                                      messages=[{"bindings": []}, binding],
                                      insertions=[{"source_event_id": prep.event_id, "target_pointer": "/messages/1/content", "content": text}] if prep else [])
                    observe(recorder, "model.response", {}, model_call_id=witness.model_call_id)
                insertion = [{"source_event_id": prep.event_id, "target_pointer": "/messages/0/content", "content": text}] if prep else []
                request = observe(recorder, "model.request", {"messages": [message]}, messages=[binding], insertions=insertion)
                observe(recorder, "model.response", {}, model_call_id=request.model_call_id)
                turns.append({"turn": request.turn_id, "first": first.event_id, "decision": decision.event_id,
                              "decision_id": decision.decision_id, "operation": start.operation_id,
                              "result": end.event_id, "prepared": prep.event_id if prep else None,
                              "request": request.event_id, "witness": witness.event_id if witness else request.event_id})
    finally:
        closed = recorder.close()
        assert closed.portable and closed.writer_stopped
    return path, run_id, turns


def mutate(path, sql, parameters=()):
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(sql, parameters)
        connection.commit()


def details(path, event_id, update):
    with closing(sqlite3.connect(path)) as connection:
        value = json.loads(connection.execute("SELECT details_json FROM events WHERE event_id=?", (event_id,)).fetchone()[0])
        update(value)
        connection.execute("UPDATE events SET details_json=? WHERE event_id=?", (json.dumps(value), event_id))
        connection.commit()


def gate(path, run_id=None, **kwargs):
    return inspect.gate(path, run_id, expect=EXPECT, min_activity=MINIMUM, **kwargs)


def item(result, name):
    assert result["ok"], result
    return next(value for value in result["data"]["items"] if value["id"] == name)


@pytest.mark.parametrize("capture", ["content", "metadata"])
@pytest.mark.parametrize("prepared", [False, True])
def test_gate_accepts_original_evidence_preserving_raw_facts(tmp_path, capture, prepared):
    path, run, turns = record(tmp_path, capture=capture, prepared=prepared)
    before = path.read_bytes()
    raw = inspect.explain(path, run, turns[0]["turn"])
    result = gate(path)
    assert result["ok"] and result["data"]["status"] == "pass", result
    assert result["data"]["evaluation_complete"] is True
    assert result["scope"]["run_id"] == run
    assert result["data"]["expectations"] == {"boundaries": sorted(EXPECT), "min_activity": MINIMUM, "answers": "all"}
    assert result["data"]["actual_activity"] == MINIMUM
    assert result["data"]["stats"]["text_mismatch"] == int(prepared)
    assert inspect.explain(path, run, turns[0]["turn"]) == raw
    assert before == path.read_bytes()
    assert "Tool result: 42" not in json.dumps(result)


@pytest.mark.parametrize("status", ["ok", "tool_error"])
@pytest.mark.parametrize("attribution", ["propagated", "dispatch", "host"])
def test_explicit_attribution_tool_error_and_discovery_controls(tmp_path, status, attribution):
    path, run, _ = record(tmp_path, status=status, attribution=attribution, discovery=True)
    result = gate(path, run)
    assert result["ok"] and result["data"]["status"] == "pass", result
    assert item(result, "tool_attribution")["applicable"] == 1
    assert item(result, "operation_lifecycle")["applicable"] == 2


@pytest.mark.parametrize("expect", [[], ["model"], ["host", "mcp"], ["model", "mcp"], ["model", "host", "host"], "model,host", ["model", "host", 1]])
def test_gate_requires_explicit_host_boundaries(tmp_path, expect):
    result = inspect.gate(tmp_path / "absent.sqlite", expect=expect, min_activity={"model_requests": 1})
    assert not result["ok"] and result["error"]["reason"] == "invalid_expect"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("minimum", [{}, {"turns": 1}, {"turns": 0}, {"model_requests": 0}, {"model_requests": True},
                                     {"model_requests": 1.0}, {"model_requests": -1}, {"model_requests": 2**63}, {"unknown": 1}])
def test_gate_rejects_vacuous_or_malformed_activity(tmp_path, minimum):
    result = inspect.gate(tmp_path / "absent.sqlite", expect=EXPECT, min_activity=minimum)
    assert not result["ok"] and result["error"]["code"] == "invalid_request"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("configured", [False, True])
def test_empty_recording_and_empty_turn_cannot_pass(tmp_path, configured):
    path = tmp_path / "empty.sqlite"
    coverage = COVERAGE if configured else {"producers": {"model": None, "host": None, "mcp": None}}
    recorder = Recorder(path, capture="content", coverage=coverage)
    if configured:
        with recorder.turn("No observed activity"):
            pass
    assert recorder.close().portable
    result = inspect.gate(path, expect=EXPECT, min_activity={"turns": 1, "model_requests": 1})
    assert result["ok"] and result["data"]["status"] == "fail", result
    assert result["data"]["actual_activity"]["turns"] == int(configured)
    assert result["data"]["actual_activity"]["model_requests"] == 0
    assert item(result, "minimum_activity")["failed"] == (1 if configured else 2)


@pytest.mark.parametrize("prepared", [False, True])
def test_true_or_changed_preparation_mismatch_fails(tmp_path, prepared):
    path, run, _ = record(tmp_path, prepared=prepared, submitted="Changed text")
    result = gate(path, run)
    assert result["data"]["status"] == "fail", result
    assert item(result, "answer_comparisons")["failed"] == 1


@pytest.mark.parametrize("damage", ["disabled", "unsupported-preparation", "missing-source", "missing-witness",
                                    "unresolved", "omitted", "original-unresolved", "original-omitted"])
def test_unavailable_comparison_or_association_never_passes(tmp_path, damage):
    path, run, turns = record(tmp_path, capture="metadata", prepared=True, comparisons=damage != "disabled", replay=True)
    last = turns[0]
    if damage == "unsupported-preparation":
        details(path, last["prepared"], lambda value: value["result_text_digest"].update(projection="unsupported/1"))
    elif damage == "missing-source":
        mutate(path, "UPDATE links SET source_event_id='absent' WHERE relation='transformed_from'")
    elif damage == "missing-witness":
        mutate(path, "DELETE FROM events WHERE event_id=?", (last["witness"],))
    elif damage in {"unresolved", "original-unresolved", "omitted", "original-omitted"}:
        original = damage.startswith("original-")
        target = last["witness"] if original else last["request"]
        pointer = "/messages/1/content" if original else "/messages/0/content"
        if damage.endswith("omitted"):
            details(path, target, lambda value: value.update(unresolved_answers_omitted_count=1))
        else:
            details(path, target, lambda value: value.update(unresolved_answers=[{"pointer": pointer, "reason": "capture_unavailable"}]))
    result = gate(path, run)
    assert result["ok"] and result["data"]["status"] != "pass", result
    assert item(result, "answer_comparisons")["unknown"] > 0 or item(result, "answer_comparisons")["failed"] > 0


@pytest.mark.parametrize("damage", ["none", "missing-decision", "non-authoritative", "wrong-model", "missing-dispatch", "dispatch-sources", "dispatch-order"])
def test_tool_call_attribution_requires_authoritative_consistent_evidence(tmp_path, damage):
    path, run, turns = record(tmp_path, attribution="dispatch" if damage.startswith("dispatch") or damage == "missing-dispatch" else "none" if damage == "none" else "propagated")
    last = turns[0]
    if damage == "missing-decision":
        mutate(path, "DELETE FROM events WHERE event_id=?", (last["decision"],))
    elif damage == "non-authoritative":
        mutate(path, "UPDATE events SET provenance='imported' WHERE event_id=?", (last["decision"],))
    elif damage == "wrong-model":
        mutate(path, "UPDATE operations SET model_call_id='another-call'")
        mutate(path, "UPDATE events SET model_call_id='another-call' WHERE kind IN ('mcp.request','mcp.response')")
    elif damage == "missing-dispatch":
        mutate(path, "DELETE FROM events WHERE kind='host.dispatch'")
    elif damage == "dispatch-sources":
        mutate(path, "UPDATE events SET details_json=json_set(details_json,'$.decision_event_ids',json('[]')) WHERE kind='host.dispatch'")
    elif damage == "dispatch-order":
        mutate(path, "UPDATE events SET sequence=99999 WHERE kind='host.dispatch'")
    result = gate(path, run)
    assert result["ok"] and result["data"]["status"] != "pass", result
    assert item(result, "tool_attribution")["status"] in {"fail", "unknown"}


@pytest.mark.parametrize("damage", ["incomplete-turn", "loss", "missing-operation", "non-authoritative"])
def test_capture_integrity_unknowns_cannot_hide_behind_activity(tmp_path, damage):
    path, run, turns = record(tmp_path)
    if damage == "incomplete-turn":
        mutate(path, "UPDATE turns SET ended_at=NULL")
    elif damage == "loss":
        mutate(path, "UPDATE runs SET dropped_events=1")
    elif damage == "missing-operation":
        mutate(path, "DELETE FROM operations")
    else:
        mutate(path, "UPDATE events SET provenance='imported' WHERE event_id=?", (turns[0]["result"],))
    result = gate(path, run)
    assert result["ok"] and result["data"]["status"] != "pass", result


@pytest.mark.parametrize("damage", ["mismatch", "unknown"])
def test_decisive_evidence_after_200th_turn_is_evaluated(tmp_path, damage):
    path, run, turns = record(tmp_path, count=201, bad_after=200 if damage == "mismatch" else None)
    if damage == "unknown":
        details(path, turns[-1]["request"], lambda value: value.update(unresolved_answers_omitted_count=1))
    result = gate(path, run)
    assert result["ok"] and result["data"]["evaluation_complete"] is True, result
    assert result["data"]["status"] == ("fail" if damage == "mismatch" else "unknown"), result
    assert result["data"]["actual_activity"]["turns"] == 201
    assert result["data"]["actual_activity"]["answer_occurrences"] == 201
    assert item(result, "answer_comparisons")["applicable"] == 201
    assert item(result, "answer_comparisons")["witnesses"][0]["ids"]["request_event_id"] == turns[-1]["request"]


def test_full_counts_survive_witness_and_output_sampling(tmp_path):
    path, run, _ = record(tmp_path, count=31, bad_after=0)
    result = gate(path, run, max_output_bytes=8192)
    comparisons = item(result, "answer_comparisons")
    assert result["data"]["status"] == "fail" and result["data"]["evaluation_complete"] is True
    assert comparisons["failed"] == comparisons["applicable"] == 31
    assert len(comparisons["witnesses"]) <= 10
    assert comparisons["witnesses_omitted"] == 31 - len(comparisons["witnesses"])
    assert len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()) <= 8192


def test_late_failure_dominates_unknowns_after_witness_samples_are_full(tmp_path):
    path, run, turns = record(tmp_path, count=201, bad_after=200)
    for turn in turns[:20]:
        details(path, turn["request"], lambda value: value.update(unresolved_answers_omitted_count=1))
    result = gate(path, run, max_output_bytes=8192)
    comparisons = item(result, "answer_comparisons")
    assert result["data"]["status"] == "fail" and result["data"]["evaluation_complete"] is True
    assert comparisons["applicable"] == 201
    assert comparisons["unknown"] == 20 and comparisons["failed"] == 1
    assert comparisons["witnesses_omitted"] == 21 - len(comparisons["witnesses"])
    assert all(witness["ids"]["request_event_id"] != turns[-1]["request"] for witness in comparisons["witnesses"])


def test_mcp_boundary_is_optional_but_host_model_expectations_are_explicit(tmp_path):
    path = tmp_path / "model.sqlite"
    coverage = {"producers": {"model": "test.model", "host": "test.host", "mcp": None}, "model_complete": True}
    recorder = Recorder(path, capture="metadata", coverage=coverage)
    with recorder.turn("No tool call requested"):
        request = observe(recorder, "model.request", {"messages": []}, messages=[])
        observe(recorder, "model.response", {}, model_call_id=request.model_call_id)
    assert recorder.close().portable
    result = inspect.gate(path, expect=["model", "host"], min_activity={"model_requests": 1, "model_responses": 1})
    assert result["ok"] and result["data"]["status"] == "pass", result
    assert item(result, "coverage.mcp")["status"] == "not_applicable"
    scoped = inspect.gate(path, expect=["model", "host"], min_activity={"model_requests": 1}, answers="mcp")
    assert scoped["data"]["status"] == "unknown"
    assert item(scoped, "mcp_answer_scope")["witnesses"][0]["reason"] == "no_mcp_answers_in_scope"


def test_one_owned_snapshot_and_connection_cleanup(tmp_path, monkeypatch):
    from evidattice import _inspect_common, _inspect_gate

    path, run, _ = record(tmp_path)
    mutate(path, "PRAGMA journal_mode=WAL")
    opened = []
    original_open = _inspect_common.open_read
    original_check = _inspect_gate._check

    def open_read(ctx, selected_path):
        original_open(ctx, selected_path)
        opened.append(ctx.connection)

    def change_after_snapshot(ctx, expected, **kwargs):
        # open_read has already selected and pinned the schema and run snapshot.
        mutate(path, "UPDATE runs SET dropped_events=1")
        return original_check(ctx, expected, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(_inspect_common, "open_read", open_read)
        patch.setattr(_inspect_gate, "_check", change_after_snapshot)
        first = gate(path, run)
    assert first["data"]["status"] == "pass", first
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")
    assert gate(path, run)["data"]["status"] == "fail"


@pytest.mark.parametrize("answers", ["all", "mcp"])
def test_timeout_and_required_output_failure_never_return_partial_pass(tmp_path, monkeypatch, answers):
    from evidattice import _inspect_gate

    path, run, _ = record(tmp_path)
    original = _inspect_gate._check

    def expire(ctx, expected, **kwargs):
        result = original(ctx, expected, **kwargs)
        ctx.deadline = 0
        return result

    with monkeypatch.context() as patch:
        patch.setattr(_inspect_gate, "_check", expire)
        timed_out = gate(path, run, answers=answers)
    assert not timed_out["ok"] and timed_out["error"]["code"] == "query_timeout"
    assert timed_out["data"] is None
    small = gate(path, run, answers=answers, max_output_bytes=1024)
    assert not small["ok"] and small["error"]["code"] == "limit_exceeded"
    assert small["data"] is None


@pytest.mark.parametrize("case,expected", [("pass", 0), ("fail", 2), ("unknown", 4), ("bounded", 1), ("timeout", 1)])
def test_actual_cli_exit_matches_gate_status(tmp_path, case, expected):
    path, run, _ = record(tmp_path, submitted="Changed" if case == "fail" else None, comparisons=case != "unknown")
    command = [sys.executable, "-I", "-B", "-m", "evidattice", "gate", str(path),
               "--run", run, "--expect", "model,host,mcp"]
    if case != "missing":
        command += ["--min-model-requests", "2", "--min-answer-occurrences", "1"]
    if case == "bounded":
        command += ["--max-output-bytes", "1024"]
    if case == "timeout":
        command += ["--timeout", "0.000001"]
    completed = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert completed.returncode == expected, (completed.stdout, completed.stderr)
    result = json.loads(completed.stdout)
    if case in {"pass", "fail", "unknown"}:
        assert result["data"]["status"] == case
    else:
        assert not result["ok"]
    if case == "timeout":
        assert result["error"]["code"] == "query_timeout"
        assert gate(path, run)["data"]["status"] == "pass"


def test_display_cutoff_is_counted_before_envelope_pruning(tmp_path):
    path, run, _ = record(tmp_path)
    mutate(path, "UPDATE runs SET started_at=?", ("x" * 1000,))
    result = gate(path, run)
    assert result["ok"] and result["data"]["status"] == "unknown", result
    assert item(result, "evidence_bounds")["unknown"] == 1


def test_equal_bytes_cannot_substitute_a_future_result(tmp_path):
    path, run, turns = record(tmp_path, count=2)
    first, second = turns
    mutate(path, "UPDATE links SET details_json=json_set(details_json,'$.result_event_id',?) WHERE relation='answers' AND witness_event_id=?",
           (second["result"], first["request"]))
    result = gate(path, run)
    assert result["ok"] and result["data"]["status"] == "fail", result
    assert item(result, "answer_comparisons")["failed"] == 1


@pytest.mark.parametrize("kind", ["mcp.request", "mcp.response"])
def test_extra_authoritative_endpoint_cannot_reuse_a_valid_operation(tmp_path, kind):
    path, run, _ = record(tmp_path)
    with closing(sqlite3.connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        row = dict(connection.execute("SELECT * FROM events WHERE kind=?", (kind,)).fetchone())
        row["event_id"] += "-extra"
        row["sequence"] = connection.execute("SELECT max(sequence)+1 FROM events").fetchone()[0]
        connection.execute("INSERT INTO events (" + ",".join(row) + ") VALUES (" + ",".join("?" for _ in row) + ")", tuple(row.values()))
        connection.commit()
    result = gate(path, run)
    assert result["ok"] and result["data"]["status"] == "fail", result
    assert item(result, "tool_witnesses")["failed"] == 1


@pytest.mark.parametrize("kind", ["mcp.request", "mcp.response"])
def test_canonical_mcp_endpoint_requires_mcp_boundary(tmp_path, kind):
    path, run, _ = record(tmp_path)
    mutate(path, "UPDATE events SET boundary='host',source_id='test.host' WHERE kind=?", (kind,))
    result = gate(path, run)
    assert result["ok"] and result["data"]["status"] == "fail", result
    assert item(result, "tool_witnesses")["failed"] == 1


def test_original_witness_precedes_later_replay_but_still_requires_prior_result(tmp_path):
    path, run, turns = record(tmp_path, replay=True)
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute("SELECT sequence,event_id FROM events ORDER BY sequence DESC").fetchall()
        connection.executemany("UPDATE events SET sequence=? WHERE event_id=?", [(sequence * 10, event_id) for sequence, event_id in rows])
        connection.commit()
    mutate(path, "UPDATE events SET sequence=(SELECT sequence FROM events WHERE event_id=?)+1 WHERE event_id=?",
           (turns[0]["witness"], turns[0]["result"]))
    result = gate(path, run)
    assert result["ok"] and result["data"]["status"] == "fail", result
    assert item(result, "answer_comparisons")["failed"] == 2


def test_answer_source_requires_its_authoritative_model_request(tmp_path):
    path, run, turns = record(tmp_path, attribution="host")
    mutate(path, "UPDATE events SET model_call_id='missing-call' WHERE event_id=?", (turns[0]["decision"],))
    result = gate(path, run)
    assert result["ok"] and result["data"]["status"] == "unknown", result
    assert item(result, "answer_comparisons")["unknown"] == 1


def test_explicit_result_reuse_across_turns_is_not_inferred_operation_ownership(tmp_path):
    path, run, _ = record(tmp_path, count=2, reuse_result=True)
    result = gate(path, run)
    assert result["ok"] and result["data"]["status"] == "pass", result


@pytest.mark.parametrize("capture", ["content", "metadata"])
def test_prepared_replay_has_independent_valid_original_and_current_occurrences(tmp_path, capture):
    path, run, _ = record(tmp_path, capture=capture, prepared=True, replay=True)
    result = gate(path, run)
    assert result["ok"] and result["data"]["status"] == "pass", result
    assert result["data"]["stats"]["text_mismatch"] == 2
    assert item(result, "answer_comparisons")["applicable"] == 2


@pytest.mark.parametrize("kind", ["model.request", "model.response", "model.tool_call", "host.tool_result", "mcp.request"])
def test_known_event_contract_requires_its_declared_boundary(tmp_path, kind):
    if kind.startswith("model."):
        path = tmp_path / "recording.sqlite"
        recorder = Recorder(path, capture="content", coverage=COVERAGE)
        with recorder.turn("Model-only observation"):
            request = observe(recorder, "model.request", {"messages": []}, messages=[])
            decision = observe(recorder, "model.tool_call", {}, name="answer", model_call_id=request.model_call_id)
            observe(recorder, "model.response", {}, model_call_id=request.model_call_id)
            with recorder.dispatch(action="refuse", name="answer", arguments={}, decision_event_ids=[decision.event_id]):
                pass
        assert recorder.close().portable
    else:
        path, _, _ = record(tmp_path, prepared=True, discovery=True)
    expected = inspect.gate(path, expect=EXPECT, min_activity={"model_requests": 1})
    assert expected["ok"] and expected["data"]["status"] == "pass", expected
    boundary = "model" if kind.startswith("host.") else "host"
    mutate(path, "UPDATE events SET boundary=?,source_id=? WHERE kind=?" + (" AND method='tools/list'" if kind == "mcp.request" else ""),
           (boundary, "test." + boundary, kind))
    result = inspect.gate(path, expect=EXPECT, min_activity={"model_requests": 1})
    assert result["ok"] and result["data"]["status"] == "fail", result
    assert item(result, "authoritative_observations")["failed"] > 0


def local_answers(tmp_path, *, count=1, capture="metadata", competing=None,
                  replay=False, later_attempt=False, include_mcp=True, bad_mcp=False, selected_mcp=False):
    """Real explicit local dispatches; no guessed attempt or result identity."""
    path = tmp_path / "local.sqlite"
    rec = Recorder(path, capture=capture, coverage=COVERAGE, comparisons=True,
                   limits={"ordinary_items": 10000, "ordinary_bytes": 64 * 1024 * 1024,
                           "completion_items": 1000, "completion_bytes": 8 * 1024 * 1024,
                           "committed_cache_items": 10000})
    run = rec.capture_scope().run_id
    locals_ = []
    try:
        for _ in range(count):
            with rec.turn("Local selection"):
                first = observe(rec, "model.request", {"messages": []}, messages=[])
                choice = observe(rec, "model.tool_call", {}, name="local", model_call_id=first.model_call_id)
                observe(rec, "model.response", {}, model_call_id=first.model_call_id)
                dispatches = []
                for index in range(2 if competing in {"local", "execute"} else 1):
                    with rec.dispatch(action="execute" if index and competing == "execute" else "local",
                                      name="local", arguments={}, decision_event_ids=[choice.event_id]):
                        dispatches.append(rec.capture_scope().dispatch_event_id)
                        observe(rec, "host.tool_result", "local text", sources=[])
                if competing == "propagated":
                    start = rec.start_operation(scope=rec.capture_scope(), client_id="test", method="tools/call",
                        name="local", arguments={}, link_basis="propagated", decision_id=choice.decision_id)
                    assert start.status == "accepted"
                    selected = rec.finish_operation(start.ticket, result="local text", status="ok", text_paths=[""])
                    assert selected.status == "accepted"
                message = {"role": "tool", "content": "local text"}
                binding = {"bindings": [{"decision_event_id": choice.event_id, "result_event_id": selected.event_id if selected_mcp else None,
                                         "pointer": "/content", "text_paths": [""]}]}
                request = observe(rec, "model.request", {"messages": [message]}, messages=[binding])
                observe(rec, "model.response", {}, model_call_id=request.model_call_id)
                if later_attempt:
                    with rec.dispatch(action="local", name="local", arguments={}, decision_event_ids=[choice.event_id]):
                        observe(rec, "host.tool_result", "later text", sources=[])
                replay_request = request
                if replay:
                    replay_request = observe(rec, "model.request", {"messages": [{"role": "user", "content": "Context"}, message]},
                                             messages=[{"bindings": []}, binding])
                    observe(rec, "model.response", {}, model_call_id=replay_request.model_call_id)
                locals_.append({"decision": choice.event_id, "first": first.event_id,
                                "dispatch": dispatches[0], "request": request.event_id,
                                "replay": replay_request.event_id, "turn": request.turn_id})
        if include_mcp:
            with rec.turn("Independent MCP selection"):
                first = observe(rec, "model.request", {"messages": []}, messages=[])
                choice = observe(rec, "model.tool_call", {}, name="remote", model_call_id=first.model_call_id)
                observe(rec, "model.response", {}, model_call_id=first.model_call_id)
                start = rec.start_operation(scope=rec.capture_scope(), client_id="test", method="tools/call", name="remote",
                    arguments={}, link_basis="propagated", decision_id=choice.decision_id)
                assert start.status == "accepted"
                end = rec.finish_operation(start.ticket, result="42", status="ok", text_paths=[""])
                assert end.status == "accepted"
                message = {"role": "tool", "content": "changed" if bad_mcp else "42"}
                request = observe(rec, "model.request", {"messages": [message]}, messages=[{"bindings": [
                    {"decision_event_id": choice.event_id, "result_event_id": end.event_id,
                     "pointer": "/content", "text_paths": [""]}]}])
                observe(rec, "model.response", {}, model_call_id=request.model_call_id)
    finally:
        closed = rec.close()
        assert closed.portable and closed.writer_stopped
    return path, run, locals_


def test_local_origin_explanation_preserves_unknown_raw_comparison(tmp_path):
    path, run, rows = local_answers(tmp_path)
    result = inspect.explain(path, run, rows[0]["turn"], model_call_id=None)
    # Select the actual second call from the public turn response.
    result = inspect.explain(path, run, rows[0]["turn"], model_call_id=result["data"]["calls"][-1]["model_call_id"])
    answer = result["data"]["detail"]["input_answers"][0]
    assert answer.get("origin") == "local", answer
    assert answer["text_equal"] is None and answer["comparison_reason"] == "result_unavailable"


def test_gate_text_keeps_verdict_when_details_exhaust_budget(tmp_path):
    from evidattice._inspect_text import render
    path, run, _ = record(tmp_path, count=11, bad_after=0)
    result = gate(path, run)
    text = render(result, 512)
    assert "VERDICT: FAIL" in text
    assert "Answer comparison scope: all" in text
    assert "Excluded local answer occurrences (including replay): 0" in text
    assert "CUTOFF:" in text
    assert len(text.encode()) <= 512


@pytest.mark.parametrize("capture", ["metadata", "content"])
@pytest.mark.parametrize("replay", [False, True])
def test_explicit_mcp_scope_excludes_only_validated_local_occurrences(tmp_path, capture, replay):
    path, run, rows = local_answers(tmp_path, capture=capture, replay=replay)
    before = inspect.check(path, run, EXPECT)
    default = inspect.gate(path, run, expect=EXPECT, min_activity={"answer_occurrences": 1})
    scoped = inspect.gate(path, run, expect=EXPECT, min_activity={"answer_occurrences": 1}, answers="mcp")
    assert default["data"]["status"] == "unknown"
    assert scoped["ok"] and scoped["data"]["status"] == "pass", scoped
    data = scoped["data"]
    assert data["expectations"]["answers"] == "mcp"
    assert data["excluded_count"] == 1 + replay
    assert data["mcp_answer_count"] == 1
    assert data["stats"] == default["data"]["stats"]
    assert data["stats"]["text_unknown"] == 1 + replay
    assert all(row["ids"]["dispatch_event_id"] == rows[0]["dispatch"] for row in data["excluded"])
    assert inspect.check(path, run, EXPECT) == before


@pytest.mark.parametrize("competing", ["local", "execute", "propagated"])
def test_shared_decision_attempts_cannot_be_excluded(tmp_path, competing):
    path, run, _ = local_answers(tmp_path, competing=competing)
    result = inspect.gate(path, run, expect=EXPECT, min_activity={"answer_occurrences": 1}, answers="mcp")
    assert result["data"]["status"] == "unknown", result
    assert result["data"]["excluded_count"] == 0
    assert item(result, "answer_comparisons")["unknown"] == 1


def test_replayed_local_binding_uses_original_execution_interval(tmp_path):
    path, run, _ = local_answers(tmp_path, replay=True, later_attempt=True)
    result = inspect.gate(path, run, expect=EXPECT, min_activity={"answer_occurrences": 1}, answers="mcp")
    assert result["data"]["status"] == "pass", result
    assert result["data"]["excluded_count"] == 2


@pytest.mark.parametrize("damage", ["loss", "coverage", "relation", "omitted", "unresolved", "decision", "request", "dispatch", "sources", "result-int", "result-empty", "result-missing", "result-absent"])
def test_local_exclusion_cannot_hide_independent_or_invalid_evidence(tmp_path, damage):
    path, run, rows = local_answers(tmp_path)
    local = rows[0]
    if damage == "loss":
        mutate(path, "UPDATE runs SET dropped_events=1")
    elif damage == "coverage":
        mutate(path, "UPDATE runs SET coverage_json=json_set(coverage_json,'$.producers.host',NULL)")
    elif damage == "relation":
        mutate(path, "UPDATE links SET witness_event_id='absent' WHERE relation='answers' AND target_event_id=?", (local["request"],))
    elif damage in {"omitted", "unresolved"}:
        details(path, local["request"], lambda d: d.update(
            unresolved_answers_omitted_count=1) if damage == "omitted" else d.update(
            unresolved_answers=[{"pointer": "/messages/0/content", "reason": "capture_unavailable"}]))
    elif damage == "decision":
        mutate(path, "UPDATE events SET model_call_id='absent' WHERE event_id=?", (local["decision"],))
    elif damage == "request":
        mutate(path, "UPDATE events SET boundary='host' WHERE event_id=?", (local["request"],))
    elif damage == "dispatch":
        details(path, local["dispatch"], lambda d: d.update(complete=False))
    elif damage == "sources":
        details(path, local["dispatch"], lambda d: d.update(decision_event_ids=[]))
    elif damage == "result-absent":
        mutate(path, "UPDATE links SET details_json=json_remove(details_json,'$.result_event_id') WHERE relation='answers' AND target_event_id=?", (local["request"],))
    else:
        value = {"result-int": 5, "result-empty": "", "result-missing": "missing-mcp-result"}[damage]
        mutate(path, "UPDATE links SET details_json=json_set(details_json,'$.result_event_id',?) WHERE relation='answers' AND target_event_id=?", (value, local["request"]))
    result = inspect.gate(path, run, expect=EXPECT, min_activity={"answer_occurrences": 1}, answers="mcp")
    assert result["ok"] and result["data"]["status"] != "pass", result
    if damage not in {"loss", "coverage"}:
        assert result["data"]["excluded_count"] == 0


def test_mcp_scope_missing_selected_result_never_borrows_another_result(tmp_path):
    path, run, turns = record(tmp_path, count=2)
    mutate(path, "DELETE FROM events WHERE event_id=?", (turns[0]["result"],))
    result = gate(path, run, answers="mcp")
    assert result["data"]["status"] != "pass"
    assert result["data"]["excluded_count"] == 0
    assert result["data"]["mcp_answer_count"] == 1


def test_no_mcp_answers_is_explicit_scope_unknown_and_failure_still_wins(tmp_path):
    path, run, _ = local_answers(tmp_path, include_mcp=False)
    result = inspect.gate(path, run, expect=EXPECT, min_activity={"answer_occurrences": 1}, answers="mcp")
    assert result["data"]["status"] == "unknown"
    assert item(result, "mcp_answer_scope")["witnesses"][0]["reason"] == "no_mcp_answers_in_scope"
    mutate(path, "UPDATE runs SET dropped_events=1")
    assert inspect.gate(path, run, expect=EXPECT, min_activity={"answer_occurrences": 1}, answers="mcp")["data"]["status"] == "fail"


def test_late_failure_after_many_exclusions_and_bounded_samples(tmp_path):
    path, run, _ = local_answers(tmp_path, count=201, bad_mcp=True)
    result = inspect.gate(path, run, expect=EXPECT, min_activity={"answer_occurrences": 1}, answers="mcp", max_output_bytes=8192)
    assert result["ok"] and result["data"]["status"] == "fail", result
    assert result["data"]["excluded_count"] == 201
    assert result["data"]["actual_activity"]["answer_occurrences"] == 202
    assert result["data"]["excluded_omitted_count"] == 201 - len(result["data"]["excluded"])
    assert len(result["data"]["excluded"]) <= 10
    assert item(result, "answer_comparisons")["failed"] == 1
    assert len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()) <= 8192


@pytest.mark.parametrize("answers", [None, "local", "MCP", [], True])
def test_invalid_answer_scope_is_a_configuration_error(tmp_path, answers):
    result = inspect.gate(tmp_path / "absent.sqlite", expect=EXPECT, min_activity={"answer_occurrences": 1}, answers=answers)
    assert not result["ok"] and result["error"]["reason"] == "invalid_answers"


def test_actual_gate_cli_scope_text_and_useful_usage(tmp_path):
    path, run, _ = local_answers(tmp_path)
    base = [sys.executable, "-I", "-B", "-m", "evidattice", "gate", str(path)]
    command = base + ["--run", run, "--expect", "model,host,mcp", "--min-answer-occurrences", "1", "--answers", "mcp"]
    raw = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    text = subprocess.run(command + ["--text"], cwd=tmp_path, capture_output=True, text=True)
    assert raw.returncode == text.returncode == 0, (raw.stdout, raw.stderr, text.stdout, text.stderr)
    assert json.loads(raw.stdout)["data"]["excluded_count"] == 1
    assert "VERDICT: PASS" in text.stdout and "Answer comparison scope: mcp" in text.stdout
    assert "not verified" in text.stdout and "No MCP result to compare (expected" in text.stdout
    default = subprocess.run(base + ["--run", run], cwd=tmp_path, capture_output=True, text=True)
    expectations = json.loads(default.stdout)["data"]["expectations"]
    assert sorted(expectations["boundaries"]) == ["host", "mcp", "model"]
    assert expectations["min_activity"] == {"answer_occurrences": 1} and expectations["answers"] == "all"


def test_explicit_selected_mcp_identity_survives_shared_decision_attempts(tmp_path):
    path, run, _ = local_answers(tmp_path, competing="propagated", selected_mcp=True)
    result = inspect.gate(path, run, expect=EXPECT, min_activity={"answer_occurrences": 1}, answers="mcp")
    assert result["data"]["status"] == "pass", result
    assert result["data"]["excluded_count"] == 0
    assert result["data"]["mcp_answer_count"] == 2


def test_local_occurrence_uncertainty_is_location_specific(tmp_path):
    path, run, rows = local_answers(tmp_path, replay=True)
    details(path, rows[0]["replay"], lambda d: d.update(
        unresolved_answers=[{"pointer": "/messages/0/content", "reason": "capture_unavailable"}]))
    result = inspect.gate(path, run, expect=EXPECT, min_activity={"answer_occurrences": 1}, answers="mcp")
    # The unrelated gap remains a whole-recording unknown; both independently
    # valid local comparisons are still identified at their own locations.
    assert result["data"]["status"] != "pass"
    assert result["data"]["excluded_count"] == 2


def test_scoped_text_keeps_summary_before_long_selection_path(tmp_path):
    from evidattice._inspect_text import render
    path, run, _ = local_answers(tmp_path)
    result = inspect.gate(path, run, expect=EXPECT, min_activity={"answer_occurrences": 1}, answers="mcp")
    text = render(result, 512, selected_path="/" + "x" * 2000)
    assert "VERDICT: PASS" in text and "scope: mcp" in text
    assert "(including replay): 1" in text and "not verified" in text
    assert "CUTOFF:" in text and len(text.encode()) <= 512


@pytest.mark.parametrize("minimum", [{}, {"turns": 0}, {"answer_occurrences": True}, {"unknown": 1}])
def test_auto_profile_pre_storage_activity_validation(tmp_path, minimum):
    result = inspect.gate(tmp_path / "absent.sqlite", min_activity=minimum)
    assert not result["ok"] and result["error"]["code"] == "invalid_request"
    assert list(tmp_path.iterdir()) == []


def test_proxy_auto_profile_mcp_tool_forwarding_and_explicit_override(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from evidattice._inspect_gate import ACTIVITY
    from evidattice._inspect_text import render
    from evidattice._mcp_inspect import _Recording

    proxy = tmp_path / "proxy.sqlite"
    rec = Recorder(proxy, capture="content",
                   coverage={"producers": {"model": None, "host": None, "mcp": "mfr.proxy"}, "model_complete": False})
    try:
        start = rec.start_operation(scope=rec.capture_scope(), client_id="proxy",
                                    method="tools/call", name="tool", arguments={})
        assert start.status == "accepted"
        assert rec.finish_operation(start.ticket, status="tool_error", result="boom",
                                    error={"origin": "tool", "type": "tool_error", "code": -1}).status == "accepted"
    finally:
        assert rec.close().portable

    result = inspect.gate(proxy)
    assert result["ok"] and result["data"]["status"] == "pass", result
    assert result["data"]["expectations"] == {"boundaries": ["mcp"], "min_activity": {"tool_calls": 1}, "answers": "all"}
    assert tuple(result["data"]["actual_activity"]) == ACTIVITY
    assert item(result, "model_coverage")["status"] == "not_applicable"
    assert item(result, "tool_attribution")["status"] == "not_applicable"
    assert "MCP-only proxy evidence cannot establish this verdict" not in render(result)

    # MCP _Recording.call forwards omitted expect/min_activity as None verbatim.
    recording_handle = _Recording(proxy, False)
    spy = Mock(wraps=inspect.gate)
    monkeypatch.setattr(inspect, "gate", spy)
    mcp_res = recording_handle.call("gate", {})
    assert mcp_res["ok"] and mcp_res["data"]["status"] == "pass"
    assert spy.call_args.kwargs == {"expect": None, "min_activity": None}
    monkeypatch.undo()

    explicit = recording_handle.call("gate", {"expect": ["model", "host", "mcp"]})
    assert explicit["ok"] and explicit["data"]["status"] == "fail"
    assert "MCP-only proxy evidence cannot establish this verdict" in render(explicit)

    # Zero tool calls -> FAIL; capture loss -> FAIL; incomplete close -> UNKNOWN.
    empty_proxy = tmp_path / "proxy-empty.sqlite"
    rec = Recorder(empty_proxy, capture="content",
                   coverage={"producers": {"model": None, "host": None, "mcp": "mfr.proxy"}, "model_complete": False})
    assert rec.close().portable
    empty_res = inspect.gate(empty_proxy)
    assert empty_res["ok"] and empty_res["data"]["status"] == "fail"
    assert item(empty_res, "minimum_activity")["failed"] == 1

    loss_proxy = tmp_path / "proxy-loss.sqlite"
    loss_proxy.write_bytes(proxy.read_bytes())
    mutate(loss_proxy, "UPDATE runs SET dropped_events=1")
    assert inspect.gate(loss_proxy)["data"]["status"] == "fail"

    inc_proxy = tmp_path / "proxy-inc.sqlite"
    inc_proxy.write_bytes(proxy.read_bytes())
    mutate(inc_proxy, "UPDATE runs SET close_state='incomplete'")
    assert inspect.gate(inc_proxy)["data"]["status"] == "unknown"


def test_host_only_behavior_and_boundary_conflicts(tmp_path):
    from evidattice._inspect_gate import ACTIVITY
    from evidattice.behavior import BehaviorRecorder

    clean = tmp_path / "clean.sqlite"
    with BehaviorRecorder(clean) as rec:
        with rec.scenario("ok") as sc:
            with sc.operation("step"):
                pass
            sc.measure("latency", 1.5, unit="ms")
            sc.check("healthy", "pass")

    passed = inspect.gate(clean)
    assert passed["ok"] and passed["data"]["status"] == "pass", passed
    assert passed["data"]["expectations"] == {"boundaries": ["host"], "min_activity": {"turns": 1}, "answers": "all"}
    assert tuple(passed["data"]["actual_activity"]) == ACTIVITY
    assert item(passed, "model_coverage")["status"] == "not_applicable"
    assert item(passed, "host_outcomes")["status"] == "pass"

    # Model-policy min_activity={"turns": 1} fails when inferred on model+host, passes on host-only.
    assert inspect.gate(clean, min_activity={"turns": 1})["data"]["status"] == "pass"
    model_path, _, _ = record(tmp_path)
    vacuous = inspect.gate(model_path, min_activity={"turns": 1})
    assert not vacuous["ok"] and vacuous["error"]["reason"] == "invalid_activity"

    for kind in ("host.operation", "host.measurement", "host.check"):
        damaged = tmp_path / f"bad-{kind}.sqlite"
        damaged.write_bytes(clean.read_bytes())
        mutate(damaged, "UPDATE events SET boundary='model' WHERE kind=?", (kind,))
        res = inspect.gate(damaged)
        assert res["ok"] and res["data"]["status"] == "fail"
        assert item(res, "authoritative_observations")["failed"] > 0

    bad_check = tmp_path / "bad-check.sqlite"
    with BehaviorRecorder(bad_check) as rec:
        with rec.scenario("s") as sc:
            sc.check("budget", "fail", reason="exceeded")
    res_check = inspect.gate(bad_check)
    assert res_check["ok"] and res_check["data"]["status"] == "fail"
    assert item(res_check, "host_outcomes")["failed"] == 1

    unknown_check = tmp_path / "unknown-check.sqlite"
    with BehaviorRecorder(unknown_check) as rec:
        with rec.scenario("s") as sc:
            sc.check("maybe", "unknown")
    res_unknown = inspect.gate(unknown_check)
    assert res_unknown["ok"] and res_unknown["data"]["status"] == "unknown"
    assert item(res_unknown, "host_outcomes")["unknown"] == 1

    bad_op = tmp_path / "bad-op.sqlite"
    with BehaviorRecorder(bad_op) as rec:
        with rec.scenario("s") as sc:
            with pytest.raises(RuntimeError):
                with sc.operation("boom"):
                    raise RuntimeError("boom")
    res_op = inspect.gate(bad_op)
    assert res_op["ok"] and res_op["data"]["status"] == "fail"
    assert item(res_op, "host_outcomes")["failed"] == 1


def test_pytest_recordings_fail_reruns_pass_and_crashed_worker_unknown(tmp_path):
    from .test_pytest_scope import _run_pytest, _write_suite

    suite = tmp_path / "suite"
    _write_suite(suite, "test_fail.py", "def test_fail():\n    assert 1 == 2\n")
    fail_db = tmp_path / "pytest-fail.sqlite"
    assert _run_pytest(suite, f"--evidattice-recording={fail_db}", "test_fail.py").returncode == 1
    fail_res = inspect.gate(fail_db)
    assert fail_res["ok"] and fail_res["data"]["status"] == "fail"
    assert item(fail_res, "host_outcomes")["failed"] > 0

    counter = tmp_path / "rerun-count.txt"
    _write_suite(suite, "test_flaky.py", f"""
        from pathlib import Path
        def test_flaky(evidattice_scenario):
            p = Path({str(counter)!r})
            n = int(p.read_text()) + 1 if p.exists() else 1
            p.write_text(str(n))
            if n == 1:
                evidattice_scenario.check("attempt_ok", "fail")
                assert False
            evidattice_scenario.check("attempt_ok", "pass")
    """)
    rerun_db = tmp_path / "pytest-reruns.sqlite"
    assert _run_pytest(suite, "--reruns=2", f"--evidattice-recording={rerun_db}", "test_flaky.py").returncode == 0
    rerun_res = inspect.gate(rerun_db)
    assert rerun_res["ok"] and rerun_res["data"]["status"] == "pass", rerun_res
    assert item(rerun_res, "host_outcomes")["status"] == "pass"

    _write_suite(suite, "test_crash.py", "import os\ndef test_ok():\n    assert True\ndef test_crash():\n    os._exit(1)\n")
    crash_db = tmp_path / "pytest-crash.sqlite"
    assert _run_pytest(suite, "-n", "2", "-p", "no:rerunfailures", f"--evidattice-recording={crash_db}", "test_crash.py").returncode != 0
    crash_res = inspect.gate(crash_db)
    assert crash_res["ok"] and crash_res["data"]["status"] == "unknown", crash_res
    assert item(crash_res, "capture_health")["status"] == "unknown"


def test_cli_gate_forwarding_and_mixed_profile_directory_selection_both_orders(tmp_path, monkeypatch, capsys):
    import os
    from unittest.mock import Mock
    from evidattice import cli, demo
    from evidattice.behavior import BehaviorRecorder

    folder = tmp_path / "mixed-dir"
    folder.mkdir()
    assert demo.main(["--output-dir", str(folder)]) == 0
    demo_db = folder / "evidattice-demo.sqlite"
    beh_db = folder / "behavior.sqlite"
    with BehaviorRecorder(beh_db) as rec:
        with rec.scenario("failing") as sc:
            sc.check("broken", "fail")

    # Verify cli._dispatch forwards expect=None and min_activity=None verbatim.
    spy = Mock(wraps=inspect.gate)
    monkeypatch.setattr(inspect, "gate", spy)
    monkeypatch.setattr(sys, "argv", ["evidattice", "gate", str(beh_db)])
    assert cli.main() == 2
    assert spy.call_args.kwargs["expect"] is None
    assert spy.call_args.kwargs["min_activity"] is None
    capsys.readouterr()
    monkeypatch.undo()

    # Order 1: older passing demo DB + newer failing BehaviorRecorder DB -> selects BehaviorRecorder (exit 2).
    os.utime(demo_db, (100, 100))
    os.utime(beh_db, (200, 200))
    monkeypatch.setattr(sys, "argv", ["evidattice", "gate", str(folder)])
    exit_fail = cli.main()
    out_fail = capsys.readouterr()
    assert exit_fail == 2
    assert str(beh_db.resolve()) in out_fail.err
    assert json.loads(out_fail.out)["data"]["expectations"]["boundaries"] == ["host"]

    # Order 2: older failing BehaviorRecorder DB + newer passing demo DB -> selects demo DB (exit 0).
    os.utime(beh_db, (100, 100))
    os.utime(demo_db, (300, 300))
    monkeypatch.setattr(sys, "argv", ["evidattice", "gate", str(folder)])
    exit_pass = cli.main()
    out_pass = capsys.readouterr()
    assert exit_pass == 0
    assert str(demo_db.resolve()) in out_pass.err
    assert json.loads(out_pass.out)["data"]["expectations"]["boundaries"] == ["host", "mcp", "model"]


def test_real_local_text_and_text_block_tools_and_demo_mixed_end_to_end(tmp_path):
    import asyncio
    from evidattice import demo
    from evidattice._inspect_text import render
    from evidattice.easy import AgentRecorder

    def run_local(name, result_value, submitted, *, async_call=False, prepared=False):
        path = tmp_path / f"{name}.sqlite"
        with AgentRecorder(path, capture="content", all_model_calls_recorded=True) as rec:
            conv = rec.conversation("chat")
            with conv.turn("local-turn"):
                with conv.model_call({"messages": []}) as call:
                    call.done({"content": "call"})
                chosen = call.choice("echo", {})
                with chosen.run(local=True) as attempt:
                    if async_call:
                        async def produce():
                            return result_value
                        assert asyncio.run(attempt.acall(produce)) == result_value
                    else:
                        assert attempt.call(lambda: result_value) == result_value
                msg = attempt.answer({"role": "tool", "content": submitted}, prepared=prepared)
                with conv.model_call({"messages": [msg]}) as call2:
                    call2.done({"content": "done"})
        return path

    # Faithful sync text and async text blocks -> PASS, origin='local', text_equal=True, no 'No MCP result'.
    text_ok = run_local("text-ok", "42", "42")
    res_ok = inspect.gate(text_ok)
    assert res_ok["ok"] and res_ok["data"]["status"] == "pass", res_ok
    witness = res_ok["data"]["answer_witnesses"][0]
    assert witness["origin"] == "local" and witness["text_equal"] is True
    assert witness["ids"]["result_event_id"] is not None and witness["ids"]["dispatch_event_id"] is not None
    assert "No MCP result to compare" not in render(res_ok)

    blocks = [{"type": "text", "text": "alpha"}, {"type": "text", "text": "beta"}]
    blocks_ok = run_local("blocks-ok", blocks, blocks, async_call=True)
    res_blocks = inspect.gate(blocks_ok)
    assert res_blocks["ok"] and res_blocks["data"]["status"] == "pass", res_blocks
    assert res_blocks["data"]["answer_witnesses"][0]["origin"] == "local"
    assert res_blocks["data"]["answer_witnesses"][0]["text_equal"] is True

    # Prepared local text -> PASS.
    prep_ok = run_local("prep-ok", "42", "Tool says: 42", prepared=True)
    assert inspect.gate(prep_ok)["data"]["status"] == "pass"

    # Mutated text -> FAIL with text_mismatch.
    text_bad = run_local("text-bad", "42", "43")
    res_bad = inspect.gate(text_bad)
    assert res_bad["ok"] and res_bad["data"]["status"] == "fail"
    assert item(res_bad, "answer_comparisons")["witnesses"][0]["reason"] == "text_mismatch"

    # Non-text dict -> result_event_id=None, UNKNOWN on answers='all', emits 'No MCP result to compare'.
    dict_local = run_local("dict-local", {"k": 1}, "1")
    res_dict = inspect.gate(dict_local)
    assert res_dict["ok"] and res_dict["data"]["status"] == "unknown"
    assert res_dict["data"]["answer_witnesses"][0]["ids"]["result_event_id"] is None
    assert "No MCP result to compare" in render(res_dict)

    # Tampered local host.tool_result (transformed_from link or bad order/boundary) -> FAIL.
    tampered_transformed = tmp_path / "tampered-transformed.sqlite"
    tampered_transformed.write_bytes(text_ok.read_bytes())
    result_event_id = witness["ids"]["result_event_id"]
    with closing(sqlite3.connect(tampered_transformed)) as db:
        run_id = db.execute("SELECT run_id FROM runs").fetchone()[0]
        src_id = db.execute("SELECT event_id FROM events WHERE kind='model.request' ORDER BY sequence LIMIT 1").fetchone()[0]
        db.execute(
            "INSERT INTO links (link_id,run_id,witness_event_id,source_event_id,target_event_id,"
            "relation,source_slot,source_pointer,target_slot,target_pointer,details_json) "
            "VALUES ('l-fake',?,?,?,?, 'transformed_from','payload','',NULL,NULL,'{}')",
            (run_id, result_event_id, src_id, result_event_id),
        )
        db.commit()
    res_transformed = inspect.gate(tampered_transformed)
    assert res_transformed["ok"] and res_transformed["data"]["status"] == "fail"
    assert item(res_transformed, "answer_comparisons")["failed"] == 1

    tampered_order = tmp_path / "tampered-order.sqlite"
    tampered_order.write_bytes(text_ok.read_bytes())
    dispatch_id = witness["ids"]["dispatch_event_id"]
    with closing(sqlite3.connect(tampered_order)) as db:
        d_seq = db.execute("SELECT sequence FROM events WHERE event_id=?", (dispatch_id,)).fetchone()[0]
        r_seq = db.execute("SELECT sequence FROM events WHERE event_id=?", (result_event_id,)).fetchone()[0]
        db.execute("UPDATE events SET sequence=-10 WHERE event_id=?", (dispatch_id,))
        db.execute("UPDATE events SET sequence=? WHERE event_id=?", (d_seq, result_event_id))
        db.execute("UPDATE events SET sequence=? WHERE event_id=?", (r_seq, dispatch_id))
        db.commit()
    res_order = inspect.gate(tampered_order)
    assert res_order["ok"] and res_order["data"]["status"] == "fail"

    # Demo 'mixed' run stays UNKNOWN on answers='all' and PASS on answers='mcp'.
    demo_dir = tmp_path / "demo-mixed"
    demo_dir.mkdir()
    assert demo.main(["--output-dir", str(demo_dir)]) == 0
    demo_db = demo_dir / "evidattice-demo.sqlite"
    with closing(sqlite3.connect(demo_db)) as db:
        mixed_run = db.execute(
            "SELECT run_id FROM runs WHERE json_extract(environment_json,'$.demo_case')='mixed'"
        ).fetchone()[0]
    assert inspect.gate(demo_db, mixed_run)["data"]["status"] == "unknown"
    assert inspect.gate(demo_db, mixed_run, answers="mcp")["data"]["status"] == "pass"


def _wait_committed(path, run_id, min_events):
    import time

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            run_present = db.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone()
            count = db.execute("SELECT count(*) FROM observed_events WHERE run_id=?", (run_id,)).fetchone()[0]
        if run_present and count >= min_events:
            return
        time.sleep(0.01)
    raise AssertionError(f"Expected run {run_id} with at least {min_events} observed events to commit.")


def test_decision_aware_default_gate_qa_custom_minima_and_mcp_inference(tmp_path):
    from evidattice.easy import AgentRecorder

    qa = tmp_path / "qa.sqlite"
    with AgentRecorder(qa) as rec:
        conv = rec.conversation("qa")
        with conv.turn("What is 2+2?"):
            with conv.model_call({"messages": [{"role": "user", "content": "What is 2+2?"}]}) as call:
                call.done({"content": "4"})

    qa_res = inspect.gate(qa)
    assert qa_res["ok"] and qa_res["data"]["status"] == "pass", qa_res
    assert qa_res["data"]["expectations"] == {
        "boundaries": ["host", "model"],
        "min_activity": {"model_responses": 1},
        "answers": "all",
    }
    assert item(qa_res, "decision_accountability")["status"] == "not_applicable"

    # Custom positive non-turn activity minima work; turns-only remains rejected for model+host.
    for key in ("model_requests", "model_responses"):
        custom = inspect.gate(qa, min_activity={key: 1})
        assert custom["ok"] and custom["data"]["status"] == "pass", (key, custom)
    for key in ("decisions", "tool_calls", "answer_occurrences"):
        custom_unmet = inspect.gate(qa, min_activity={key: 1})
        assert custom_unmet["ok"] and custom_unmet["data"]["status"] == "fail", (key, custom_unmet)
        assert item(custom_unmet, "minimum_activity")["failed"] == 1
    vacuous = inspect.gate(qa, min_activity={"turns": 1})
    assert not vacuous["ok"] and vacuous["error"]["reason"] == "invalid_activity"

    # Explicit expect=["model", "host", "mcp"] keeps mcp required even when 0 MCP events exist.
    explicit_qa = inspect.gate(qa, expect=["model", "host", "mcp"])
    assert explicit_qa["ok"] and explicit_qa["data"]["status"] == "pass", explicit_qa
    assert explicit_qa["data"]["expectations"]["boundaries"] == ["host", "mcp", "model"]

    no_mcp_producer = tmp_path / "no-mcp-producer.sqlite"
    rec_nomcp = Recorder(
        no_mcp_producer,
        capture="content",
        coverage={"producers": {"model": "m", "host": "h", "mcp": None}, "model_complete": True},
    )
    with rec_nomcp.turn("qa"):
        req = observe(rec_nomcp, "model.request", {"messages": []}, messages=[])
        observe(rec_nomcp, "model.response", {}, model_call_id=req.model_call_id)
    assert rec_nomcp.close().portable
    assert inspect.gate(no_mcp_producer)["data"]["status"] == "pass"
    strict_fail = inspect.gate(no_mcp_producer, expect=["model", "host", "mcp"])
    assert strict_fail["ok"] and strict_fail["data"]["status"] == "fail"
    assert item(strict_fail, "coverage.mcp")["status"] == "fail"

    # Empty 0-response model+host runs (0 turns or empty turn) still fail minimum_activity.
    for with_empty_turn in (False, True):
        empty = tmp_path / f"empty-{with_empty_turn}.sqlite"
        with AgentRecorder(empty) as rec:
            if with_empty_turn:
                conv = rec.conversation("qa")
                with conv.turn("empty"):
                    pass
        empty_res = inspect.gate(empty)
        assert empty_res["ok"] and empty_res["data"]["status"] == "fail", empty_res
        assert empty_res["data"]["expectations"] == {
            "boundaries": ["host", "model"],
            "min_activity": {"model_responses": 1},
            "answers": "all",
        }
        assert item(empty_res, "minimum_activity")["failed"] == 1

    # AgentRecorder run with MCP activity retains mcp in inferred boundaries.
    easy_mcp = tmp_path / "easy-mcp.sqlite"
    rec_easy_mcp = Recorder(
        easy_mcp,
        capture="content",
        coverage={"producers": {"model": "easy.model", "host": "easy.host", "mcp": "easy.mcp"}, "model_complete": True},
    )
    with rec_easy_mcp.turn("mcp"):
        req = observe(rec_easy_mcp, "model.request", {"messages": []}, messages=[])
        dec = observe(rec_easy_mcp, "model.tool_call", {}, name="ping", model_call_id=req.model_call_id)
        observe(rec_easy_mcp, "model.response", {}, model_call_id=req.model_call_id)
        start = rec_easy_mcp.start_operation(
            scope=rec_easy_mcp.capture_scope(), client_id="tools", method="tools/call",
            name="ping", arguments={}, link_basis="propagated", decision_id=dec.decision_id,
        )
        assert start.status == "accepted"
        end = rec_easy_mcp.finish_operation(start.ticket, status="ok", result="pong", text_paths=[""])
        assert end.status == "accepted"
        msg = {"role": "tool", "content": "pong"}
        req2 = observe(rec_easy_mcp, "model.request", {"messages": [msg]}, messages=[{"bindings": [
            {"decision_event_id": dec.event_id, "result_event_id": end.event_id, "pointer": "/content", "text_paths": [""]},
        ]}])
        observe(rec_easy_mcp, "model.response", {}, model_call_id=req2.model_call_id)
    assert rec_easy_mcp.close().portable
    mcp_res = inspect.gate(easy_mcp)
    assert mcp_res["ok"] and mcp_res["data"]["status"] == "pass", mcp_res
    assert mcp_res["data"]["expectations"] == {
        "boundaries": ["host", "mcp", "model"],
        "min_activity": {"answer_occurrences": 1},
        "answers": "all",
    }


def test_decision_accountability_dropped_refused_deferred_and_multiturn_ordering(tmp_path):
    from evidattice.behavior import BehaviorRecorder

    def build_two_decisions(name, second_mode):
        path = tmp_path / f"{name}.sqlite"
        rec = Recorder(path, capture="content", coverage=COVERAGE)
        with rec.turn("two-tools"):
            req1 = observe(rec, "model.request", {"messages": []}, messages=[])
            d1 = observe(rec, "model.tool_call", {"arguments": {"i": 1}}, name="t1", model_call_id=req1.model_call_id)
            d2 = observe(rec, "model.tool_call", {"arguments": {"i": 2}}, name="t2", model_call_id=req1.model_call_id)
            observe(rec, "model.response", {}, model_call_id=req1.model_call_id)
            with rec.dispatch(action="local", name="t1", arguments={"i": 1}, decision_event_ids=[d1.event_id]):
                r1 = observe(rec, "host.tool_result", "ok1", sources=[], text_paths=[""])
            if second_mode in {"refuse", "defer"}:
                with rec.dispatch(action=second_mode, name="t2", arguments={"i": 2}, decision_event_ids=[d2.event_id]):
                    pass
            elif second_mode == "local_dropped":
                with rec.dispatch(action="local", name="t2", arguments={"i": 2}, decision_event_ids=[d2.event_id]):
                    observe(rec, "host.tool_result", "ok2", sources=[], text_paths=[""])
            msg1 = {"role": "tool", "content": "ok1"}
            req2 = observe(rec, "model.request", {"messages": [msg1]}, messages=[{"bindings": [
                {"decision_event_id": d1.event_id, "result_event_id": r1.event_id, "pointer": "/content", "text_paths": [""]},
            ]}])
            observe(rec, "model.response", {}, model_call_id=req2.model_call_id)
        assert rec.close().portable
        return path, d2.event_id

    # 1 answered + 1 silently dropped (and local-executed-but-unanswered) -> FAIL decision_accountability, check stays 9 items PASS.
    for mode in ("dropped", "local_dropped"):
        bad_path, dropped_id = build_two_decisions(mode, mode)
        gate_res = inspect.gate(bad_path)
        assert gate_res["ok"] and gate_res["data"]["status"] == "fail", gate_res
        assert gate_res["data"]["required_failures"] == ["decision_accountability"]
        acct = item(gate_res, "decision_accountability")
        assert (acct["applicable"], acct["observed"], acct["failed"], acct["unknown"]) == (2, 2, 1, 0)
        assert acct["witnesses"][0]["reason"] == "unanswered_decision"
        assert acct["witnesses"][0]["ids"]["decision_event_id"] == dropped_id
        check_res = inspect.check(bad_path)
        assert check_res["ok"] and check_res["data"]["status"] == "pass"
        assert len(check_res["data"]["items"]) == 9
        doc_res = inspect.diagnose(bad_path)
        assert doc_res["ok"]
        unanswered = [entry for entry in doc_res["data"]["diagnostics"] if entry["code"] == "unanswered_decision"]
        assert len(unanswered) == 1 and unanswered[0]["location"]["event_id"] == dropped_id

    # 1 answered + 1 refuse/defer -> PASS gate, 0 unanswered_decision in doctor.
    for mode in ("refuse", "defer"):
        ok_path, _ = build_two_decisions(mode, mode)
        gate_res = inspect.gate(ok_path)
        assert gate_res["ok"] and gate_res["data"]["status"] == "pass", gate_res
        acct = item(gate_res, "decision_accountability")
        assert (acct["applicable"], acct["observed"], acct["failed"], acct["unknown"]) == (2, 2, 0, 0)
        assert not any(entry["code"] == "unanswered_decision" for entry in inspect.diagnose(ok_path)["data"]["diagnostics"])

    # All-refused / all-deferred single-decision runs pass without requiring an answer occurrence.
    for mode in ("refuse", "defer"):
        only_path = tmp_path / f"only-{mode}.sqlite"
        rec = Recorder(only_path, capture="content", coverage=COVERAGE)
        with rec.turn(f"only-{mode}"):
            req = observe(rec, "model.request", {"messages": []}, messages=[])
            dec = observe(rec, "model.tool_call", {"arguments": {}}, name="blocked", model_call_id=req.model_call_id)
            observe(rec, "model.response", {}, model_call_id=req.model_call_id)
            with rec.dispatch(action=mode, name="blocked", arguments={}, decision_event_ids=[dec.event_id]):
                pass
        assert rec.close().portable
        res = inspect.gate(only_path)
        assert res["ok"] and res["data"]["status"] == "pass", res
        assert res["data"]["expectations"]["min_activity"] == {"model_responses": 1}
        assert item(res, "decision_accountability")["status"] == "pass"

    # Partial model coverage with no later request is UNKNOWN (not FAIL), while a skipping later request is FAIL.
    partial_path = tmp_path / "partial-model.sqlite"
    rec = Recorder(partial_path, capture="content",
                   coverage={"producers": COVERAGE["producers"], "model_complete": False})
    with rec.turn("partial-no-later"):
        req = observe(rec, "model.request", {"messages": []}, messages=[])
        observe(rec, "model.tool_call", {}, name="t", model_call_id=req.model_call_id)
        observe(rec, "model.response", {}, model_call_id=req.model_call_id)
    assert rec.close().portable
    partial_res = inspect.gate(partial_path, min_activity={"model_responses": 1})
    assert partial_res["ok"] and partial_res["data"]["status"] == "unknown", partial_res
    assert item(partial_res, "decision_accountability")["witnesses"][0]["reason"] == "model_coverage_unavailable"

    # Multi-turn ordering: (Q&A -> 2-tools 1-dropped) FAILS; (2-tools 1-refused+1-answered -> Q&A) PASSES.
    order_fail = tmp_path / "order-qa-then-drop.sqlite"
    rec = Recorder(order_fail, capture="content", coverage=COVERAGE)
    with rec.turn("turn1-qa", conversation_id="conv"):
        r0 = observe(rec, "model.request", {"messages": []}, messages=[])
        observe(rec, "model.response", {}, model_call_id=r0.model_call_id)
    with rec.turn("turn2-drop", conversation_id="conv"):
        r1 = observe(rec, "model.request", {"messages": []}, messages=[])
        d1 = observe(rec, "model.tool_call", {}, name="a", model_call_id=r1.model_call_id)
        d2 = observe(rec, "model.tool_call", {}, name="b", model_call_id=r1.model_call_id)
        observe(rec, "model.response", {}, model_call_id=r1.model_call_id)
        with rec.dispatch(action="local", name="a", arguments={}, decision_event_ids=[d1.event_id]):
            res1 = observe(rec, "host.tool_result", "1", sources=[], text_paths=[""])
        r2 = observe(rec, "model.request", {"messages": [{"role": "tool", "content": "1"}]}, messages=[{"bindings": [
            {"decision_event_id": d1.event_id, "result_event_id": res1.event_id, "pointer": "/content", "text_paths": [""]},
        ]}])
        observe(rec, "model.response", {}, model_call_id=r2.model_call_id)
    assert rec.close().portable
    order_fail_gate = inspect.gate(order_fail)
    assert order_fail_gate["data"]["status"] == "fail"
    assert order_fail_gate["data"]["required_failures"] == ["decision_accountability"]
    assert item(order_fail_gate, "decision_accountability")["witnesses"][0]["ids"]["decision_event_id"] == d2.event_id
    assert inspect.check(order_fail)["data"]["status"] == "pass" and len(inspect.check(order_fail)["data"]["items"]) == 9
    assert any(d["code"] == "unanswered_decision" and d["location"]["event_id"] == d2.event_id
               for d in inspect.diagnose(order_fail)["data"]["diagnostics"])

    order_pass = tmp_path / "order-refused-then-qa.sqlite"
    rec = Recorder(order_pass, capture="content", coverage=COVERAGE)
    with rec.turn("turn1-tools", conversation_id="conv"):
        r1 = observe(rec, "model.request", {"messages": []}, messages=[])
        d1 = observe(rec, "model.tool_call", {}, name="a", model_call_id=r1.model_call_id)
        d2 = observe(rec, "model.tool_call", {}, name="b", model_call_id=r1.model_call_id)
        observe(rec, "model.response", {}, model_call_id=r1.model_call_id)
        with rec.dispatch(action="local", name="a", arguments={}, decision_event_ids=[d1.event_id]):
            res1 = observe(rec, "host.tool_result", "1", sources=[], text_paths=[""])
        with rec.dispatch(action="refuse", name="b", arguments={}, decision_event_ids=[d2.event_id]):
            pass
        r2 = observe(rec, "model.request", {"messages": [{"role": "tool", "content": "1"}]}, messages=[{"bindings": [
            {"decision_event_id": d1.event_id, "result_event_id": res1.event_id, "pointer": "/content", "text_paths": [""]},
        ]}])
        observe(rec, "model.response", {}, model_call_id=r2.model_call_id)
    with rec.turn("turn2-qa", conversation_id="conv"):
        r3 = observe(rec, "model.request", {"messages": []}, messages=[])
        observe(rec, "model.response", {}, model_call_id=r3.model_call_id)
    assert rec.close().portable
    order_pass_gate = inspect.gate(order_pass)
    assert order_pass_gate["data"]["status"] == "pass", order_pass_gate
    assert item(order_pass_gate, "decision_accountability")["status"] == "pass"
    assert inspect.check(order_pass)["data"]["status"] == "pass" and len(inspect.check(order_pass)["data"]["items"]) == 9
    assert not any(d["code"] == "unanswered_decision" for d in inspect.diagnose(order_pass)["data"]["diagnostics"])

    # MCP-only and host-only runs mark decision_accountability not_applicable.
    beh = tmp_path / "beh-na.sqlite"
    with BehaviorRecorder(beh) as brec:
        with brec.scenario("s") as sc:
            sc.check("ok", "pass")
    assert item(inspect.gate(beh), "decision_accountability")["status"] == "not_applicable"

    proxy = tmp_path / "proxy-na.sqlite"
    prec = Recorder(proxy, capture="content",
                    coverage={"producers": {"model": None, "host": None, "mcp": "mfr.proxy"}, "model_complete": False})
    st = prec.start_operation(scope=prec.capture_scope(), client_id="proxy", method="tools/call", name="op", arguments={})
    assert st.status == "accepted"
    assert prec.finish_operation(st.ticket, status="ok", result="ok").status == "accepted"
    assert prec.close().portable
    assert item(inspect.gate(proxy), "decision_accountability")["status"] == "not_applicable"


def test_live_open_wal_run_unknown_headers_and_contradiction_fail(tmp_path):
    from evidattice._inspect_text import render
    from evidattice.behavior import BehaviorRecorder
    from evidattice.easy import AgentRecorder

    wal_path = tmp_path / "live-wal.sqlite"
    # Run 1: clean passing 0-tool Q&A run.
    with AgentRecorder(wal_path) as rec1:
        conv1 = rec1.conversation("chat")
        with conv1.turn("hello"):
            with conv1.model_call({"messages": [{"role": "user", "content": "hello"}]}) as call:
                call.done({"content": "hi"})
    run1_id = inspect.runs(wal_path)["data"]["items"][0]["run_id"]
    run1_gate = inspect.gate(wal_path, run1_id)
    assert run1_gate["ok"] and run1_gate["data"]["status"] == "pass"
    assert f'Run "{run1_id}"  close="clean"' in render(run1_gate)

    # Run 2: live open WAL appended to the same file.
    rec2 = AgentRecorder(wal_path)
    rec2.start()
    try:
        run2_id = rec2._recorder.capture_scope().run_id
        _wait_committed(wal_path, run2_id, 0)

        # Stage 1: live open Run 2 at 0 turns -> UNKNOWN (run_open), close="open" in gate/check text.
        open_zero = inspect.gate(wal_path)
        assert open_zero["ok"] and open_zero["scope"]["run_id"] == run2_id
        assert open_zero["data"]["status"] == "unknown", open_zero
        assert open_zero["data"]["required_failures"] == []
        assert item(open_zero, "minimum_activity")["status"] == "unknown"
        assert item(open_zero, "minimum_activity")["witnesses"][0]["reason"] == "run_open"
        gate_text = render(open_zero)
        assert "VERDICT: UNKNOWN" in gate_text and f'Run "{run2_id}"  close="open"' in gate_text
        check_text = render(inspect.check(wal_path))
        assert f'Run "{run2_id}"  close="open"' in check_text
        # Run 1 stays PASS when explicitly selected while Run 2 is open.
        assert inspect.gate(wal_path, run1_id)["data"]["status"] == "pass"

        # Stage 2: mid-tool (2 tool calls emitted, before 2nd model.request) -> UNKNOWN (run_open).
        conv2 = rec2.conversation("live")
        with conv2.turn("two-calls"):
            with conv2.model_call({"messages": [{"role": "user", "content": "two"}]}) as call1:
                call1.done({"content": "calling"})
                ch1 = call1.choice("t1", {"x": 1})
                ch2 = call1.choice("t2", {"x": 2})
            _wait_committed(wal_path, run2_id, 4)
            mid_gate = inspect.gate(wal_path)
            assert mid_gate["ok"] and mid_gate["data"]["status"] == "unknown", mid_gate
            assert mid_gate["data"]["required_failures"] == []
            assert item(mid_gate, "decision_accountability")["status"] == "unknown"
            assert item(mid_gate, "decision_accountability")["witnesses"][0]["reason"] == "run_open"
            assert item(mid_gate, "minimum_activity")["witnesses"][0]["reason"] == "run_open"
            assert not any(d["code"] == "unanswered_decision" for d in inspect.diagnose(wal_path)["data"]["diagnostics"])

            # Stage 3: 2nd model.request answers t1 and skips t2 while still open ->
            # gate stays UNKNOWN (run_open) until close while doctor surfaces unanswered_decision.
            with ch1.run(local=True) as att1:
                assert att1.call(lambda: "res1") == "res1"
            msg1 = att1.answer({"role": "tool", "tool_call_id": "id1", "content": "res1"})
            with conv2.model_call({"messages": [{"role": "user", "content": "two"}, msg1]}) as call2:
                call2.done({"content": "done"})
            _wait_committed(wal_path, run2_id, 8)
            skipped_gate = inspect.gate(wal_path)
            assert skipped_gate["ok"] and skipped_gate["data"]["status"] == "unknown", skipped_gate
            assert skipped_gate["data"]["required_failures"] == []
            assert item(skipped_gate, "decision_accountability")["status"] == "unknown"
            assert item(skipped_gate, "decision_accountability")["witnesses"][0]["reason"] == "run_open"
            assert any(d["code"] == "unanswered_decision" for d in inspect.diagnose(wal_path)["data"]["diagnostics"])
    finally:
        rec2.close()

    closed_gate = inspect.gate(wal_path)
    assert closed_gate["ok"] and closed_gate["data"]["status"] == "fail", closed_gate
    assert closed_gate["data"]["required_failures"] == ["decision_accountability"]
    assert item(closed_gate, "decision_accountability")["witnesses"][0]["reason"] == "unanswered_decision"

    # Open WAL run with a real text_mismatch still returns FAIL (exit 2).
    bad_wal = tmp_path / "open-mismatch.sqlite"
    rec_bad = AgentRecorder(bad_wal)
    rec_bad.start()
    try:
        bad_run_id = rec_bad._recorder.capture_scope().run_id
        conv = rec_bad.conversation("bad")
        with conv.turn("mismatch"):
            with conv.model_call({"messages": [{"role": "user", "content": "go"}]}) as c1:
                c1.done({"content": "call"})
                ch = c1.choice("echo", {})
            with ch.run(local=True) as att:
                assert att.call(lambda: "42") == "42"
            msg = att.answer({"role": "tool", "tool_call_id": "m1", "content": "99"})
            with conv.model_call({"messages": [{"role": "user", "content": "go"}, msg]}) as c2:
                c2.done({"content": "done"})
            _wait_committed(bad_wal, bad_run_id, 7)
            bad_res = inspect.gate(bad_wal)
            assert bad_res["ok"] and bad_res["data"]["status"] == "fail", bad_res
            assert "answer_comparisons" in bad_res["data"]["required_failures"]
            assert f'Run "{bad_run_id}"  close="open"' in render(bad_res)
    finally:
        rec_bad.close()

    # Open BehaviorRecorder run: 0 turns -> UNKNOWN (run_open); failed host.check -> FAIL.
    beh_wal = tmp_path / "open-beh.sqlite"
    with BehaviorRecorder(beh_wal) as brec:
        beh_run_id = brec._recorder.capture_scope().run_id
        _wait_committed(beh_wal, beh_run_id, 0)
        open_beh = inspect.gate(beh_wal)
        assert open_beh["ok"] and open_beh["data"]["status"] == "unknown", open_beh
        assert item(open_beh, "minimum_activity")["witnesses"][0]["reason"] == "run_open"
        with brec.scenario("s") as sc:
            sc.check("broken", "fail", reason="bad")
            _wait_committed(beh_wal, beh_run_id, 1)
            fail_beh = inspect.gate(beh_wal)
            assert fail_beh["ok"] and fail_beh["data"]["status"] == "fail", fail_beh
            assert "host_outcomes" in fail_beh["data"]["required_failures"]

    # Closed incomplete run with 0 activity still fails minimum_activity (minimum_not_met).
    inc_empty = tmp_path / "incomplete-empty.sqlite"
    irec = Recorder(inc_empty, capture="content", coverage=COVERAGE)
    assert irec.close().portable
    mutate(inc_empty, "UPDATE runs SET close_state='incomplete'")
    inc_res = inspect.gate(inc_empty)
    assert inc_res["ok"] and inc_res["data"]["status"] == "fail", inc_res
    assert item(inc_res, "minimum_activity")["status"] == "fail"
    assert item(inc_res, "minimum_activity")["witnesses"][0]["reason"] == "minimum_not_met"


def test_decision_accountability_epistemic_ordering_and_incomplete_refusal(tmp_path):
    from evidattice.easy import AgentRecorder

    def make_dropped(name, *, model_complete=True, second_later=False, refuse_action=None):
        path = tmp_path / f"{name}.sqlite"
        cov = {"producers": COVERAGE["producers"], "model_complete": model_complete}
        rec = Recorder(path, capture="content", coverage=cov)
        with rec.turn("epistemic-turn", conversation_id="conv"):
            r1 = observe(rec, "model.request", {"messages": []}, messages=[])
            d1 = observe(rec, "model.tool_call", {"arguments": {"i": 1}}, name="t1", model_call_id=r1.model_call_id)
            d2 = observe(rec, "model.tool_call", {"arguments": {"i": 2}}, name="t2", model_call_id=r1.model_call_id)
            observe(rec, "model.response", {}, model_call_id=r1.model_call_id)
            with rec.dispatch(action="local", name="t1", arguments={"i": 1}, decision_event_ids=[d1.event_id]):
                res1 = observe(rec, "host.tool_result", "ok1", sources=[], text_paths=[""])
            disp2_id = None
            if refuse_action is not None:
                with rec.dispatch(action=refuse_action, name="t2", arguments={"i": 2}, decision_event_ids=[d2.event_id]) as d2_ctx:
                    disp2_id = d2_ctx.receipt.event_id
            r2 = observe(rec, "model.request", {"messages": [{"role": "tool", "content": "ok1"}]}, messages=[{"bindings": [
                {"decision_event_id": d1.event_id, "result_event_id": res1.event_id, "pointer": "/content", "text_paths": [""]},
            ]}])
            observe(rec, "model.response", {}, model_call_id=r2.model_call_id)
            r3_id = None
            if second_later:
                r3 = observe(rec, "model.request", {"messages": [{"role": "user", "content": "followup"}]}, messages=[{"bindings": []}])
                observe(rec, "model.response", {}, model_call_id=r3.model_call_id)
                r3_id = r3.event_id
        assert rec.close().portable
        return path, d2.event_id, disp2_id, r3_id

    # Baseline clean closed dropped decision still FAILS decision_accountability.
    clean_drop, d2_id, _, _ = make_dropped("clean-drop")
    clean_res = inspect.gate(clean_drop)
    assert clean_res["data"]["status"] == "fail"
    assert clean_res["data"]["required_failures"] == ["decision_accountability"]
    assert item(clean_res, "decision_accountability")["witnesses"][0]["reason"] == "unanswered_decision"

    # 1. Incomplete decision -> UNKNOWN (decision_incomplete).
    inc_dec, d2_id, _, _ = make_dropped("inc-dec")
    details(inc_dec, d2_id, lambda d: d.update(complete=False))
    res = inspect.gate(inc_dec)
    assert res["data"]["status"] == "unknown" and "decision_accountability" not in res["data"]["required_failures"]
    assert item(res, "decision_accountability")["witnesses"][0]["reason"] == "decision_incomplete"

    # 2. Incomplete refuse/defer dispatch -> UNKNOWN (dispatch_incomplete).
    for action in ("refuse", "defer"):
        inc_ref, _, disp_id, _ = make_dropped(f"inc-{action}", refuse_action=action)
        details(inc_ref, disp_id, lambda d: d.update(complete=False))
        res = inspect.gate(inc_ref)
        assert res["data"]["status"] == "unknown" and "decision_accountability" not in res["data"]["required_failures"]
        assert item(res, "decision_accountability")["witnesses"][0]["reason"] == "dispatch_incomplete"

    # 3. Multiple later requests where later[0] passes and later[1] has unknown bindings -> UNKNOWN (answer_bindings_unavailable).
    multi_later, _, _, r3_id = make_dropped("multi-later", second_later=True)
    details(multi_later, r3_id, lambda d: d.update(unresolved_answers=[{"pointer": "/messages/0/content", "reason": "capture_unavailable"}]))
    res = inspect.gate(multi_later)
    assert res["data"]["status"] == "unknown" and "decision_accountability" not in res["data"]["required_failures"]
    assert item(res, "decision_accountability")["witnesses"][0]["reason"] == "answer_bindings_unavailable"

    # 4. Open or unclean close_state with later request -> UNKNOWN (run_open / capture_not_closed_cleanly).
    for state, reason in (("open", "run_open"), ("incomplete", "capture_not_closed_cleanly")):
        unclean, _, _, _ = make_dropped(f"close-{state}")
        mutate(unclean, "UPDATE runs SET close_state=?", (state,))
        res = inspect.gate(unclean)
        assert res["data"]["status"] == "unknown" and "decision_accountability" not in res["data"]["required_failures"]
        assert item(res, "decision_accountability")["witnesses"][0]["reason"] == reason

    # 5. Recorded capture loss with later request -> decision_accountability UNKNOWN (recorded_capture_loss).
    loss_path, _, _, _ = make_dropped("loss-drop")
    mutate(loss_path, "UPDATE runs SET dropped_events=1")
    res = inspect.gate(loss_path)
    assert res["data"]["status"] == "fail" and res["data"]["required_failures"] == ["capture_health"]
    assert item(res, "decision_accountability")["status"] == "unknown"
    assert item(res, "decision_accountability")["witnesses"][0]["reason"] == "recorded_capture_loss"

    # 6. model_complete=False with later request -> UNKNOWN (model_coverage_unavailable).
    partial_mc, _, _, _ = make_dropped("partial-mc", model_complete=False)
    res = inspect.gate(partial_mc)
    assert res["data"]["status"] == "unknown" and "decision_accountability" not in res["data"]["required_failures"]
    assert item(res, "decision_accountability")["witnesses"][0]["reason"] == "model_coverage_unavailable"

    # Neighbor: AgentRecorder choice.refuse() and choice.defer() pass cleanly.
    refuse_ok = tmp_path / "agent-refuse.sqlite"
    with AgentRecorder(refuse_ok) as rec:
        conv = rec.conversation("c")
        with conv.turn("refuse"):
            with conv.model_call({"messages": [{"role": "user", "content": "hi"}]}) as c1:
                c1.done({"content": "call"})
                ch = c1.choice("blocked", {"x": 1})
            assert ch.refuse().status == "accepted"
    assert inspect.gate(refuse_ok)["data"]["status"] == "pass"


@pytest.mark.parametrize("action", ["refuse", "defer"])
def test_propagated_execution_of_refused_or_deferred_decision_fails(tmp_path, action):
    path = tmp_path / f"propagated-{action}.sqlite"
    rec = Recorder(path, capture="content", coverage=COVERAGE)
    with rec.turn("conflict"):
        r1 = observe(rec, "model.request", {"messages": []}, messages=[])
        d1 = observe(rec, "model.tool_call", {"arguments": {}}, name="answer", model_call_id=r1.model_call_id)
        observe(rec, "model.response", {}, model_call_id=r1.model_call_id)
        with rec.dispatch(action=action, name="answer", arguments={}, decision_event_ids=[d1.event_id]):
            pass
        start = rec.start_operation(
            scope=rec.capture_scope(), client_id="test", method="tools/call", name="answer",
            arguments={}, link_basis="propagated", decision_id=d1.decision_id,
        )
        assert start.status == "accepted"
        end = rec.finish_operation(start.ticket, status="ok", result="42", text_paths=[""])
        assert end.status == "accepted"
        r2 = observe(rec, "model.request", {"messages": [{"role": "tool", "content": "42"}]}, messages=[{"bindings": [
            {"decision_event_id": d1.event_id, "result_event_id": end.event_id, "pointer": "/content", "text_paths": [""]},
        ]}])
        observe(rec, "model.response", {}, model_call_id=r2.model_call_id)
    assert rec.close().portable

    res = inspect.gate(path)
    assert res["ok"] and res["data"]["status"] == "fail", res
    assert "tool_attribution" in res["data"]["required_failures"]
    assert item(res, "tool_attribution")["witnesses"][0]["reason"] == "dispatch_execution_conflict"


def test_default_minimum_activity_epistemic_unknown_for_partial_coverage_and_unbound_answers(tmp_path):
    from evidattice.easy import AgentRecorder

    # 1. Single-decision partial model coverage (all_model_calls_recorded=False), default min_activity=None -> UNKNOWN.
    partial_path = tmp_path / "single-partial-mc.sqlite"
    with AgentRecorder(partial_path, all_model_calls_recorded=False) as rec:
        conv = rec.conversation("c")
        with conv.turn("partial"):
            with conv.model_call({"messages": [{"role": "user", "content": "go"}]}) as c1:
                c1.done({"content": "calling"})
                c1.choice("lookup", {"q": "a"})

    res_partial = inspect.gate(partial_path)
    assert res_partial["ok"] and res_partial["data"]["status"] == "unknown", res_partial
    assert res_partial["data"]["required_failures"] == []
    assert item(res_partial, "minimum_activity")["status"] == "unknown"
    assert item(res_partial, "minimum_activity")["witnesses"][0]["reason"] == "model_coverage_unavailable"
    assert item(res_partial, "decision_accountability")["status"] == "unknown"
    assert item(res_partial, "decision_accountability")["witnesses"][0]["reason"] == "model_coverage_unavailable"

    # Explicit min_activity={"answer_occurrences": 1} still fails minimum_activity.
    res_partial_explicit = inspect.gate(partial_path, min_activity={"answer_occurrences": 1})
    assert res_partial_explicit["ok"] and res_partial_explicit["data"]["status"] == "fail", res_partial_explicit
    assert res_partial_explicit["data"]["required_failures"] == ["minimum_activity"]
    assert item(res_partial_explicit, "minimum_activity")["witnesses"][0]["reason"] == "minimum_not_met"

    # 2. Single-decision unbound tool message (no attempt.answer), default min_activity=None -> UNKNOWN.
    unbound_path = tmp_path / "single-unbound.sqlite"
    with AgentRecorder(unbound_path) as rec:
        conv = rec.conversation("c")
        with conv.turn("unbound"):
            with conv.model_call({"messages": [{"role": "user", "content": "go"}]}) as c1:
                c1.done({"content": "calling"})
                ch = c1.choice("lookup", {"q": "a"})
            with ch.run(local=True) as att:
                assert att.call(lambda: "42") == "42"
            unbound_msg = {"role": "tool", "tool_call_id": "tc1", "content": "42"}
            with conv.model_call({"messages": [{"role": "user", "content": "go"}, unbound_msg]}) as c2:
                c2.done({"content": "done"})

    res_unbound = inspect.gate(unbound_path)
    assert res_unbound["ok"] and res_unbound["data"]["status"] == "unknown", res_unbound
    assert res_unbound["data"]["required_failures"] == []
    assert item(res_unbound, "minimum_activity")["status"] == "unknown"
    assert item(res_unbound, "minimum_activity")["witnesses"][0]["reason"] == "answer_bindings_unavailable"
    assert item(res_unbound, "decision_accountability")["status"] == "unknown"
    assert item(res_unbound, "decision_accountability")["witnesses"][0]["reason"] == "answer_bindings_unavailable"

    # Explicit min_activity={"answer_occurrences": 1} still fails minimum_activity.
    res_unbound_explicit = inspect.gate(unbound_path, min_activity={"answer_occurrences": 1})
    assert res_unbound_explicit["ok"] and res_unbound_explicit["data"]["status"] == "fail", res_unbound_explicit
    assert res_unbound_explicit["data"]["required_failures"] == ["minimum_activity"]
    assert item(res_unbound_explicit, "minimum_activity")["witnesses"][0]["reason"] == "minimum_not_met"

    # 3. Working neighbor: clean model_complete=True genuinely dropped decision still FAILS.
    dropped_path = tmp_path / "single-dropped.sqlite"
    with AgentRecorder(dropped_path) as rec:
        conv = rec.conversation("c")
        with conv.turn("dropped"):
            with conv.model_call({"messages": [{"role": "user", "content": "go"}]}) as c1:
                c1.done({"content": "calling"})
                c1.choice("lookup", {"q": "a"})
            with conv.model_call({"messages": [{"role": "user", "content": "skip"}]}) as c2:
                c2.done({"content": "done"})

    res_dropped = inspect.gate(dropped_path)
    assert res_dropped["ok"] and res_dropped["data"]["status"] == "fail", res_dropped
    assert "decision_accountability" in res_dropped["data"]["required_failures"]
    assert "minimum_activity" in res_dropped["data"]["required_failures"]


def test_answer_origin_refuse_defer_terminal_and_prepared_non_text_local_gate(tmp_path):
    # 1. answer_origin permits refuse/defer ONLY with non-null host.tool_result; execute stays unproven.
    for action, with_terminal, expected_status in (
        ("refuse", True, "pass"),
        ("defer", True, "pass"),
        ("refuse", False, "unknown"),
        ("defer", False, "unknown"),
        ("execute", True, "unknown"),
    ):
        path = tmp_path / f"origin-{action}-{with_terminal}.sqlite"
        rec = Recorder(path, capture="content", coverage={"producers": {"model": "m", "host": "h", "mcp": None}, "model_complete": True})
        with rec.turn("origin"):
            r1 = observe(rec, "model.request", {"messages": []}, messages=[])
            d1 = observe(rec, "model.tool_call", {"arguments": {}}, name="op", model_call_id=r1.model_call_id)
            observe(rec, "model.response", {}, model_call_id=r1.model_call_id)
            with rec.dispatch(action=action, name="op", arguments={}, decision_event_ids=[d1.event_id]):
                term = observe(rec, "host.tool_result", "reply", sources=[], text_paths=[""]) if with_terminal else None
            r2 = observe(rec, "model.request", {"messages": [{"role": "tool", "content": "reply"}]}, messages=[{"bindings": [
                {"decision_event_id": d1.event_id, "result_event_id": term.event_id if term is not None else None,
                 "pointer": "/content", "text_paths": [""]},
            ]}])
            observe(rec, "model.response", {}, model_call_id=r2.model_call_id)
        assert rec.close().portable
        res = inspect.gate(path)
        assert res["ok"] and res["data"]["status"] == expected_status, (action, with_terminal, res)
        if expected_status == "unknown":
            assert item(res, "answer_comparisons")["witnesses"][0]["reason"] == "local_execution_unproven"

    # 2. Low-level non-text host.tool_result + inserted_into preparation: matches PASS, differs FAIL, missing UNKNOWN.
    for mode, expected_status, expected_reason in (
        ("matches", "pass", None),
        ("differs", "fail", "prepared_text_mismatch"),
        ("missing_insertion", "unknown", "text_paths_unavailable"),
    ):
        path = tmp_path / f"prep-nontext-{mode}.sqlite"
        rec = Recorder(path, capture="metadata", coverage={"producers": {"model": "m", "host": "h", "mcp": None}, "model_complete": True})
        with rec.turn("prep-nontext"):
            r1 = observe(rec, "model.request", {"messages": []}, messages=[])
            d1 = observe(rec, "model.tool_call", {"arguments": {}}, name="lookup", model_call_id=r1.model_call_id)
            observe(rec, "model.response", {}, model_call_id=r1.model_call_id)
            with rec.dispatch(action="local", name="lookup", arguments={}, decision_event_ids=[d1.event_id]):
                raw_res = observe(rec, "host.tool_result", {"k": 1}, sources=[])
            submitted = '{"k": 99}' if mode == "differs" else '{"k": 1}'
            prep = observe(rec, "host.tool_result", '{"k": 1}', sources=[{"event_id": raw_res.event_id}], text_paths=[""])
            insertions = [] if mode == "missing_insertion" else [
                {"source_event_id": prep.event_id, "target_pointer": "/messages/0/content", "content": submitted},
            ]
            r2 = observe(rec, "model.request", {"messages": [{"role": "tool", "content": submitted}]}, messages=[{"bindings": [
                {"decision_event_id": d1.event_id, "result_event_id": raw_res.event_id,
                 "pointer": "/content", "text_paths": [""]},
            ]}], insertions=insertions)
            observe(rec, "model.response", {}, model_call_id=r2.model_call_id)
        assert rec.close().portable
        res = inspect.gate(path)
        assert res["ok"] and res["data"]["status"] == expected_status, (mode, res)
        if expected_status == "pass":
            assert res["data"]["answer_witnesses"][0]["preparation"] == "matches"
        else:
            assert item(res, "answer_comparisons")["witnesses"][0]["reason"] == expected_reason


def test_host_gate_all_turns_skipped_flag_and_text_note(tmp_path):
    from evidattice._inspect_text import render

    host_cov = {"producers": {"model": None, "host": "evidattice.pytest", "mcp": None}}

    # 1. Single skipped turn (+ a rerun turn): PASS (exit 0), all_turns_skipped=True, note after Run line.
    skipped_path = tmp_path / "all-skipped.sqlite"
    rec = Recorder(skipped_path, capture="content", coverage=host_cov)
    try:
        r_turn = rec._enter_turn("test_a", None, {}, "test_file.py::test_a", 0)
        rec._exit_turn(rec._issue_scope(r_turn.turn_id, None), "rerun")
        s_turn = rec._enter_turn("test_a", None, {}, "test_file.py::test_a", 1)
        scope = rec._issue_scope(s_turn.turn_id, None)
        assert rec.observe("host.operation", scope=scope, facts={"name": "pytest.setup", "state": "skip"}).status == "accepted"
        rec._exit_turn(scope, "skipped")
    finally:
        assert rec.close().portable

    res = inspect.gate(skipped_path)
    assert res["ok"] and res["data"]["status"] == "pass"
    assert res["data"].get("all_turns_skipped") is True
    text = render(res)
    lines = text.splitlines()
    assert lines[0] == "VERDICT: PASS"
    run_idx = next(i for i, line in enumerate(lines) if line.startswith("Run "))
    assert lines[run_idx + 1] == "Note: all recorded host turns were skipped (0 executed turn outcomes)."

    # 2. Mixed skipped + passed turns: PASS, all_turns_skipped omitted, no skipped note.
    mixed_path = tmp_path / "mixed-skipped.sqlite"
    rec2 = Recorder(mixed_path, capture="content", coverage=host_cov)
    try:
        t1 = rec2._enter_turn("test_skip", None, {}, "test_file.py::test_skip", 0)
        rec2._exit_turn(rec2._issue_scope(t1.turn_id, None), "skipped")
        t2 = rec2._enter_turn("test_pass", None, {}, "test_file.py::test_pass", 0)
        rec2._exit_turn(rec2._issue_scope(t2.turn_id, None), "passed")
    finally:
        assert rec2.close().portable

    res2 = inspect.gate(mixed_path)
    assert res2["ok"] and res2["data"]["status"] == "pass"
    assert "all_turns_skipped" not in res2["data"]
    assert "all recorded host turns were skipped" not in render(res2)


@pytest.mark.parametrize("action", ["refuse", "defer"])
def test_forged_dispatch_source_conflict_fails_gate_and_incomplete_refuse_omits_false_doctor_gap(tmp_path, action):
    from evidattice._inspect_text import render

    path = tmp_path / f"dispatch-conflict-{action}.sqlite"
    rec = Recorder(path, capture="content", coverage={"producers": {"model": "m", "host": "h", "mcp": None}, "model_complete": True})
    with rec.turn("refuse-check"):
        r1 = observe(rec, "model.request", {"messages": []}, messages=[])
        d1 = observe(rec, "model.tool_call", {"arguments": {}}, name="op", model_call_id=r1.model_call_id)
        observe(rec, "model.response", {}, model_call_id=r1.model_call_id)
        with rec.dispatch(action=action, name="op", arguments={}, decision_event_ids=[d1.event_id]) as d_ctx:
            disp_id = d_ctx.receipt.event_id
    assert rec.close().portable

    # Working neighbor: intact refuse/defer passes gate and has 0 doctor diagnostics.
    clean_gate = inspect.gate(path)
    assert clean_gate["ok"] and clean_gate["data"]["status"] == "pass"
    assert inspect.diagnose(path)["data"]["diagnostics"] == []

    # Forged/contradictory dispatch_source on complete host.dispatch -> FAIL links + FAIL gate (not UNKNOWN).
    conflict_path = tmp_path / f"forged-{action}.sqlite"
    conflict_path.write_bytes(path.read_bytes())
    details(conflict_path, disp_id, lambda d: d.update(decision_event_ids=[]))
    conflict_check = inspect.check(conflict_path)
    assert conflict_check["ok"] and conflict_check["data"]["status"] == "fail"
    assert item(conflict_check, "links")["witnesses"][0]["reason"] == "dispatch_sources_conflict"
    conflict_gate = inspect.gate(conflict_path)
    assert conflict_gate["ok"] and conflict_gate["data"]["status"] == "fail"
    assert "links" in conflict_gate["data"]["required_failures"]
    assert item(conflict_gate, "links")["witnesses"][0]["reason"] == "dispatch_sources_conflict"

    # Incomplete refuse/defer dispatch -> gate UNKNOWN (dispatch_incomplete), doctor reports observation_incomplete without false unanswered_decision.
    inc_path = tmp_path / f"incomplete-{action}.sqlite"
    inc_path.write_bytes(path.read_bytes())
    details(inc_path, disp_id, lambda d: d.update(complete=False))
    inc_gate = inspect.gate(inc_path)
    assert inc_gate["ok"] and inc_gate["data"]["status"] == "unknown"
    assert item(inc_gate, "decision_accountability")["witnesses"][0]["reason"] == "dispatch_incomplete"
    inc_codes = [d["code"] for d in inspect.diagnose(inc_path)["data"]["diagnostics"]]
    assert "observation_incomplete" in inc_codes
    assert "unanswered_decision" not in inc_codes

    # Gate answer_witnesses sets preparation='differs' on prepared_text_mismatch (and 'unknown' on raw text_mismatch).
    prep_dir = tmp_path / f"prep-diff-{action}"
    prep_dir.mkdir()
    prep_diff_path, prep_run, _ = record(prep_dir, prepared=True, submitted="Changed text")
    prep_diff_gate = gate(prep_diff_path, prep_run)
    assert prep_diff_gate["ok"] and prep_diff_gate["data"]["status"] == "fail"
    witness = prep_diff_gate["data"]["answer_witnesses"][0]
    assert witness["reason"] == "prepared_text_mismatch"
    assert witness["preparation"] == "differs"
    assert "Preparation=differs;" in render(prep_diff_gate)

    raw_dir = tmp_path / f"raw-diff-{action}"
    raw_dir.mkdir()
    raw_diff_path, raw_run, _ = record(raw_dir, prepared=False, submitted="Changed text")
    raw_diff_gate = gate(raw_diff_path, raw_run)
    assert raw_diff_gate["ok"] and raw_diff_gate["data"]["status"] == "fail"
    assert raw_diff_gate["data"]["answer_witnesses"][0]["reason"] == "text_mismatch"
    assert raw_diff_gate["data"]["answer_witnesses"][0]["preparation"] == "unknown"
