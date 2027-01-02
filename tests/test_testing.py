"""Test the assertion wrapper through real recordings and controlled gate seams."""
from unittest.mock import Mock

import pytest

from evidattice import inspect
from evidattice._inspect_common import DEFAULT_OUTPUT_BYTES, error_envelope
from evidattice._inspect_text import render
from evidattice.testing import EvidenceReadError, assert_evidence
from .test_inspection_gate import local_answers, record


def test_forwards_policy_and_returns_gate_result_without_mutating_inputs(tmp_path, monkeypatch):
    path, run, _ = local_answers(tmp_path)
    expect = ["model", "host", "mcp"]
    minimum = {"answer_occurrences": 2}
    calls = []
    gate = inspect.gate

    def observed_gate(*args, **kwargs):
        result = gate(*args, **kwargs)
        calls.append((args, kwargs, result))
        return result

    monkeypatch.setattr(inspect, "gate", observed_gate)
    result = assert_evidence(path, run=run, expect=expect, min_activity=minimum, allow_local_tools=True)

    (args, kwargs, original), = calls
    assert args == (path,)
    assert kwargs == {"run_id": run, "expect": expect, "min_activity": minimum, "answers": "mcp"}
    assert kwargs["expect"] is expect and kwargs["min_activity"] is minimum
    assert expect == ["model", "host", "mcp"] and minimum == {"answer_occurrences": 2}
    assert result is original
    assert result["scope"]["run_id"] == run
    assert result["data"]["status"] == "pass"
    assert result["data"]["expectations"]["answers"] == "mcp"
    assert result["data"]["excluded_count"] == len(result["data"]["excluded"]) == 1


def test_defaults_are_fresh_and_preserve_all_answer_scope(tmp_path, monkeypatch):
    path, run, _ = record(tmp_path)
    gate = Mock(wraps=inspect.gate)
    monkeypatch.setattr(inspect, "gate", gate)

    for _ in range(2):
        result = assert_evidence(path)
        assert result["data"]["status"] == "pass"
        assert result["scope"]["run_id"] == run
        assert result["data"]["expectations"] == {
            "boundaries": ["host", "mcp", "model"],
            "min_activity": {"answer_occurrences": 1},
            "answers": "all",
        }
    assert gate.call_count == 2
    first, second = gate.call_args_list
    assert first.kwargs == second.kwargs == {
        "run_id": None, "expect": None,
        "min_activity": None, "answers": "all",
    }


@pytest.mark.parametrize("policy", ["false", 1, None, object()])
def test_local_scope_requires_exact_boolean(tmp_path, monkeypatch, policy):
    gate = Mock()
    monkeypatch.setattr(inspect, "gate", gate)
    with pytest.raises(EvidenceReadError, match="allow_local_tools must be a boolean") as caught:
        assert_evidence(tmp_path / "unused.sqlite", allow_local_tools=policy)
    assert caught.value.reason == "invalid_allow_local_tools"
    gate.assert_not_called()


@pytest.mark.parametrize("status", ["fail", "unknown"])
def test_completed_negative_reuses_gate_explanation(tmp_path, monkeypatch, status):
    path, run, _ = (
        record(tmp_path, submitted="changed") if status == "fail" else local_answers(tmp_path)
    )
    result = inspect.gate(path, run, expect=("model", "host", "mcp"), min_activity={"answer_occurrences": 1})
    assert result["ok"] and result["data"]["status"] == status
    gate = Mock(wraps=inspect.gate)
    monkeypatch.setattr(inspect, "gate", gate)
    with pytest.raises(AssertionError, match="VERDICT: " + status.upper()) as caught:
        assert_evidence(path, run=run)
    assert str(caught.value) == render(result)
    gate.assert_called_once()


@pytest.mark.parametrize(("options", "reason"), [
    ({}, "storage_failure"),
    ({"min_activity": {}}, "invalid_activity"),
    ({"min_activity": {"answer_occurrences": True}}, "invalid_min_activity"),
    ({"expect": ("model",)}, "invalid_expect"),
    ({"expect": ("host", "mcp")}, "invalid_expect"),
    ({"run": 7}, "invalid_run_id"),
])
def test_real_read_and_configuration_errors_keep_gate_reason(tmp_path, options, reason):
    path = tmp_path / "absent.sqlite"
    with pytest.raises(EvidenceReadError) as caught:
        assert_evidence(path, **options)
    assert caught.value.reason == reason
    assert list(tmp_path.iterdir()) == []


def test_directory_selects_newest_recording_and_empty_directory_fails(tmp_path):
    import os

    path, run_id, _ = record(tmp_path)
    direct = assert_evidence(path)
    by_dir = assert_evidence(tmp_path)
    by_slash = assert_evidence(str(tmp_path) + os.sep)
    assert direct["data"]["status"] == "pass"
    assert by_dir == direct
    assert by_slash == direct
    assert by_dir["scope"]["run_id"] == run_id

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(EvidenceReadError) as caught:
        assert_evidence(empty)
    assert caught.value.reason == "no_recordings"


@pytest.mark.parametrize(("code", "reason"), [
    ("query_timeout", "deadline_expired"),
    ("limit_exceeded", "required_output"),
])
def test_wrapper_preserves_controlled_operational_envelope(tmp_path, monkeypatch, code, reason):
    message = "Original gate message."
    gate = Mock(return_value=error_envelope("gate", code, reason, message))
    monkeypatch.setattr(inspect, "gate", gate)
    with pytest.raises(EvidenceReadError) as caught:
        assert_evidence(tmp_path / "unused.sqlite")
    assert caught.value.reason == reason
    assert str(caught.value) == message
    gate.assert_called_once()


def test_wrapper_uses_renderer_byte_bound(tmp_path, monkeypatch):
    path, run, _ = record(tmp_path, submitted="changed")
    result = inspect.gate(path, run, expect=("model", "host", "mcp"), min_activity={"answer_occurrences": 1})
    # Exercise renderer truncation with a controlled envelope.
    result["unknowns"] = [{"code": "sample", "ids": {"event_id": "x" * DEFAULT_OUTPUT_BYTES}}]
    monkeypatch.setattr(inspect, "gate", Mock(return_value=result))
    with pytest.raises(AssertionError, match="VERDICT: FAIL") as caught:
        assert_evidence(path)
    explanation = str(caught.value)
    assert "CUTOFF: text byte budget reached" in explanation
    assert len(explanation.encode("utf-8")) <= DEFAULT_OUTPUT_BYTES


@pytest.mark.parametrize("exception", [RuntimeError("programmer error"), KeyboardInterrupt()])
def test_unrelated_exceptions_propagate(tmp_path, monkeypatch, exception):
    monkeypatch.setattr(inspect, "gate", Mock(side_effect=exception))
    with pytest.raises(type(exception)) as caught:
        assert_evidence(tmp_path / "unused.sqlite")
    assert caught.value is exception


def test_auto_profile_forwarding_across_proxy_behavior_and_local_recordings(tmp_path):
    from evidattice import Recorder
    from evidattice.behavior import BehaviorRecorder
    from evidattice.easy import AgentRecorder

    proxy = tmp_path / "proxy.sqlite"
    rec = Recorder(proxy, capture="content",
                   coverage={"producers": {"model": None, "host": None, "mcp": "mfr.proxy"}, "model_complete": False})
    started = rec.start_operation(scope=rec.capture_scope(), client_id="proxy", method="tools/call", name="op", arguments={})
    assert started.status == "accepted"
    assert rec.finish_operation(started.ticket, status="tool_error", result="err").status == "accepted"
    assert rec.close().portable

    proxy_pass = assert_evidence(proxy)
    assert proxy_pass["data"]["expectations"] == {
        "boundaries": ["mcp"], "min_activity": {"tool_calls": 1}, "answers": "all",
    }
    with pytest.raises(AssertionError, match="MCP-only proxy evidence cannot establish this verdict"):
        assert_evidence(proxy, expect=("model", "host", "mcp"))

    beh_pass_path = tmp_path / "beh-pass.sqlite"
    with BehaviorRecorder(beh_pass_path) as br:
        with br.scenario("ok") as sc:
            sc.check("healthy", "pass")
    beh_result = assert_evidence(beh_pass_path)
    assert beh_result["data"]["expectations"] == {
        "boundaries": ["host"], "min_activity": {"turns": 1}, "answers": "all",
    }

    beh_fail_path = tmp_path / "beh-fail.sqlite"
    with BehaviorRecorder(beh_fail_path) as br:
        with br.scenario("bad") as sc:
            sc.check("budget", "fail", reason="over")
    with pytest.raises(AssertionError, match="VERDICT: FAIL"):
        assert_evidence(beh_fail_path)

    for label, submitted, should_pass in (("local-ok", "hello", True), ("local-mutated", "tampered", False)):
        local_path = tmp_path / f"{label}.sqlite"
        with AgentRecorder(local_path, capture="content", all_model_calls_recorded=True) as ar:
            conv = ar.conversation("chat")
            with conv.turn("one"):
                with conv.model_call({"messages": []}) as call:
                    call.done({"content": "call local"})
                chosen = call.choice("echo", {})
                with chosen.run(local=True) as attempt:
                    assert attempt.call(lambda: "hello") == "hello"
                msg = attempt.answer({"role": "tool", "content": submitted})
                with conv.model_call({"messages": [msg]}) as call2:
                    call2.done({"content": "done"})
        if should_pass:
            res = assert_evidence(local_path)
            assert res["data"]["answer_witnesses"][0]["origin"] == "local"
            assert res["data"]["answer_witnesses"][0]["text_equal"] is True
        else:
            with pytest.raises(AssertionError, match="VERDICT: FAIL"):
                assert_evidence(local_path)


def test_default_path_matches_default_agent_recorder(tmp_path, monkeypatch):
    from evidattice.easy import AgentRecorder

    monkeypatch.chdir(tmp_path)
    with pytest.raises(EvidenceReadError) as absent:
        assert_evidence()
    assert absent.value.reason == "storage_failure"
    assert list(tmp_path.iterdir()) == []

    with AgentRecorder() as rec:
        conv = rec.conversation("default")
        with conv.turn("echo"):
            with conv.model_call({"messages": [{"role": "user", "content": "echo"}]}) as call:
                call.done({"content": "tool"})
            chosen = call.choice("echo", {"text": "ok"})
            with chosen.run(local=True) as attempt:
                assert attempt.call(lambda: "ok") == "ok"
            msg = attempt.answer({"role": "tool", "tool_call_id": "tc1", "content": "ok"})
            with conv.model_call({"messages": [{"role": "user", "content": "echo"}, dict(msg)]}) as call2:
                call2.done({"content": "done"})
    assert (tmp_path / "evidattice.sqlite").is_file()
    result = assert_evidence()
    assert result["data"]["status"] == "pass"


def test_assert_evidence_zero_tool_qa_dropped_decision_and_open_wal(tmp_path):
    import sqlite3
    import time
    from contextlib import closing
    from evidattice.easy import AgentRecorder

    qa_path = tmp_path / "qa.sqlite"
    with AgentRecorder(qa_path) as rec:
        conv = rec.conversation("qa")
        with conv.turn("Explain"):
            with conv.model_call({"messages": [{"role": "user", "content": "Explain"}]}) as call:
                call.done({"content": "Answer"})
    qa_result = assert_evidence(qa_path)
    assert qa_result["data"]["status"] == "pass"
    assert qa_result["data"]["expectations"] == {
        "boundaries": ["host", "model"],
        "min_activity": {"model_responses": 1},
        "answers": "all",
    }

    empty_path = tmp_path / "empty.sqlite"
    with AgentRecorder(empty_path):
        pass
    with pytest.raises(AssertionError, match="VERDICT: FAIL"):
        assert_evidence(empty_path)

    dropped_path = tmp_path / "dropped.sqlite"
    with AgentRecorder(dropped_path) as rec:
        conv = rec.conversation("drop")
        with conv.turn("two"):
            with conv.model_call({"messages": [{"role": "user", "content": "go"}]}) as call:
                call.done({"content": "calls"})
                c1 = call.choice("a", {})
                call.choice("b", {})
            with c1.run(local=True) as att:
                assert att.call(lambda: "ok") == "ok"
            msg = att.answer({"role": "tool", "tool_call_id": "1", "content": "ok"})
            with conv.model_call({"messages": [{"role": "user", "content": "go"}, msg]}) as call2:
                call2.done({"content": "done"})
    with pytest.raises(AssertionError, match="decision_accountability"):
        assert_evidence(dropped_path)

    # Live open Run 2 appended onto qa_path raises AssertionError with VERDICT: UNKNOWN and close="open".
    rec_open = AgentRecorder(qa_path)
    rec_open.start()
    try:
        run2_id = rec_open._recorder.capture_scope().run_id
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with closing(sqlite3.connect(qa_path.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT 1 FROM runs WHERE run_id=?", (run2_id,)).fetchone():
                    break
            time.sleep(0.01)
        with pytest.raises(AssertionError) as caught:
            assert_evidence(qa_path)
        assert "VERDICT: UNKNOWN" in str(caught.value)
        assert 'close="open"' in str(caught.value)
    finally:
        rec_open.close()


def test_recorder_bound_assert_evidence_multi_run_and_disabled(tmp_path, monkeypatch):
    from evidattice import AgentRecorder, BehaviorRecorder, Recorder

    monkeypatch.chdir(tmp_path)
    shared = tmp_path / "evidattice.sqlite"

    # Run 1: passing run appended into default evidattice.sqlite.
    with AgentRecorder(shared) as rec1:
        assert isinstance(rec1.run_id, str) and rec1.run_id
        conv = rec1.conversation("run1")
        with conv.turn("hello"):
            with conv.model_call({"messages": [{"role": "user", "content": "hello"}]}) as call:
                call.done({"content": "world"})
    run1_id = rec1.run_id
    assert isinstance(run1_id, str) and run1_id

    # Run 2: failing run (dropped tool decision) appended to the same file.
    with AgentRecorder(shared) as rec2:
        conv2 = rec2.conversation("run2")
        with conv2.turn("drop"):
            with conv2.model_call({"messages": [{"role": "user", "content": "go"}]}) as call2:
                call2.done({"content": "call"})
                call2.choice("unanswered", {})
    run2_id = rec2.run_id
    assert isinstance(run2_id, str) and run2_id != run1_id

    # Run 3 / 4 / 5: disabled (enabled=False, path=None) and never-started recorders.
    with AgentRecorder(shared, enabled=False) as rec3:
        assert rec3.run_id is None
    assert rec3.run_id is None

    with AgentRecorder(None) as rec4:
        assert rec4.run_id is None
    assert rec4.run_id is None

    rec5 = AgentRecorder(shared)
    assert rec5.run_id is None

    # Verify in both orders: rec1->PASS, rec2->FAIL, rec3/4/5->recording_disabled.
    for order in (("forward", (rec1, rec2, rec3, rec4, rec5)),
                  ("reverse", (rec5, rec4, rec3, rec2, rec1))):
        _, recorders = order
        for rec in recorders:
            if rec is rec1:
                passed = assert_evidence(rec)
                assert passed["data"]["status"] == "pass"
                assert passed["scope"]["run_id"] == run1_id
            elif rec is rec2:
                with pytest.raises(AssertionError, match="VERDICT: FAIL"):
                    assert_evidence(rec)
            else:
                with pytest.raises(EvidenceReadError) as caught:
                    assert_evidence(rec)
                assert caught.value.reason == "recording_disabled"

    # Matching explicit run= succeeds; conflicting explicit run= raises ValueError.
    assert assert_evidence(rec1, run=run1_id)["scope"]["run_id"] == run1_id
    for bad_run in (run2_id, "r_other", 7):
        with pytest.raises(ValueError):
            assert_evidence(rec1, run=bad_run)

    # Core Recorder and BehaviorRecorder instances bind to (rec.path, rec.run_id).
    beh_path = tmp_path / "beh.sqlite"
    with BehaviorRecorder(beh_path) as beh_ok:
        with beh_ok.scenario("ok") as sc:
            sc.check("healthy", "pass")
    with BehaviorRecorder(beh_path) as beh_fail:
        with beh_fail.scenario("bad") as sc:
            sc.check("healthy", "fail")
    assert beh_ok.run_id != beh_fail.run_id
    assert assert_evidence(beh_ok)["scope"]["run_id"] == beh_ok.run_id
    with pytest.raises(AssertionError, match="VERDICT: FAIL"):
        assert_evidence(beh_fail)
    with pytest.raises(ValueError):
        assert_evidence(beh_ok, run=beh_fail.run_id)

    for disabled_beh in (BehaviorRecorder(None), BehaviorRecorder(beh_path, enabled=False)):
        with disabled_beh:
            with disabled_beh.scenario("disabled") as sc:
                sc.check("ignored", "pass")
        with pytest.raises(EvidenceReadError) as caught_beh:
            assert_evidence(disabled_beh)
        assert caught_beh.value.reason == "recording_disabled"

    core_path = tmp_path / "core.sqlite"
    core_rec = Recorder(core_path, capture="content",
                        coverage={"producers": {"model": None, "host": "h", "mcp": None}})
    with core_rec.turn("ok") as t:
        assert core_rec.observe("host.check", scope=t.scope, facts={"name": "c", "state": "pass"}).status == "accepted"
    assert core_rec.close().portable
    assert assert_evidence(core_rec)["scope"]["run_id"] == core_rec.run_id
    with pytest.raises(ValueError):
        assert_evidence(core_rec, run="r_wrong")


def test_run_bound_assert_and_directory_resolution_interaction(tmp_path):
    import os
    from evidattice import AgentRecorder, Recorder, demo

    rec_dir = tmp_path / "recordings"
    dir_arg = str(rec_dir) + os.sep

    core_rec = Recorder(dir_arg, capture="content",
                        coverage={"producers": {"model": None, "host": "core.host", "mcp": None}})
    assert core_rec.path == (rec_dir / "evidattice.sqlite").resolve()
    with core_rec.turn("core-turn") as t:
        assert core_rec.observe("host.check", scope=t.scope, facts={"name": "ok", "state": "pass"}).status == "accepted"
    assert core_rec.close().portable

    with AgentRecorder(dir_arg) as agent_rec:
        conv = agent_rec.conversation("qa")
        with conv.turn("hello"):
            with conv.model_call({"messages": [{"role": "user", "content": "hello"}]}) as call:
                call.done({"content": "hi"})
    assert agent_rec.path == rec_dir / "evidattice.sqlite"

    # Both directory paths and run-bound recorders work cleanly.
    assert assert_evidence(core_rec)["scope"]["run_id"] == core_rec.run_id
    assert assert_evidence(agent_rec)["scope"]["run_id"] == agent_rec.run_id
    assert assert_evidence(dir_arg)["scope"]["run_id"] == agent_rec.run_id
    assert inspect.gate(dir_arg)["data"]["status"] == "pass"
    assert len(inspect.runs(dir_arg)["data"]["items"]) == 2
    assert inspect.check(dir_arg)["ok"]
    assert inspect.find_turns(dir_arg)["ok"]
    assert inspect.explain(dir_arg)["ok"]
    assert inspect.diagnose(dir_arg)["ok"]
    assert inspect.query(dir_arg, "SELECT count(*) FROM runs")["data"]["rows"] == [[2]]

    snap_out = tmp_path / "snap.sqlite"
    assert inspect.snapshot(dir_arg, snap_out)["ok"]
    assert not inspect.snapshot(dir_arg, rec_dir)["ok"]

    # Adding a newer failing DB in rec_dir switches directory selection, while assert_evidence(agent_rec) stays pinned.
    newer_fail = rec_dir / "z_newer_fail.sqlite"
    with AgentRecorder(newer_fail) as bad_rec:
        pass
    os.utime(rec_dir / "evidattice.sqlite", (100, 100))
    os.utime(newer_fail, (500, 500))
    with pytest.raises(AssertionError, match="VERDICT: FAIL"):
        assert_evidence(dir_arg)
    assert assert_evidence(agent_rec)["scope"]["run_id"] == agent_rec.run_id
    assert assert_evidence(core_rec)["scope"]["run_id"] == core_rec.run_id
    assert bad_rec.run_id is not None

    # demo --output accepts both nonexistent trailing-slash and existing directories.
    demo_new = tmp_path / "demo_new"
    assert demo.main(["--output", str(demo_new) + os.sep]) == 0
    assert (demo_new / "evidattice-demo.sqlite").is_file()
    assert assert_evidence(demo_new)["data"]["status"] == "pass"
    demo_existing = tmp_path / "demo_existing"
    demo_existing.mkdir()
    assert demo.main(["--output", str(demo_existing)]) == 0
    assert (demo_existing / "evidattice-demo.sqlite").is_file()
    assert assert_evidence(demo_existing)["data"]["status"] == "pass"


def test_assert_evidence_preserves_path_parameter_name_and_keyword_calls(tmp_path):
    import inspect as py_inspect
    from evidattice import AgentRecorder

    sig = py_inspect.signature(assert_evidence)
    assert "path" in sig.parameters
    assert sig.parameters["path"].default == "evidattice.sqlite"

    recording = tmp_path / "kw.sqlite"
    with AgentRecorder(recording) as rec:
        conv = rec.conversation("kw")
        with conv.turn("hello"):
            with conv.model_call({"messages": [{"role": "user", "content": "hello"}]}) as call:
                call.done({"content": "world"})

    by_path_kw = assert_evidence(path=recording)
    by_rec_kw = assert_evidence(path=rec)
    by_rec_pos = assert_evidence(rec)
    assert by_path_kw["data"]["status"] == "pass"
    assert by_rec_kw["scope"]["run_id"] == rec.run_id
    assert by_rec_pos["scope"]["run_id"] == rec.run_id


def test_assert_evidence_run_id_alias_and_conflict_checks(tmp_path):
    from evidattice import AgentRecorder

    shared = tmp_path / "multi.sqlite"
    with AgentRecorder(shared) as rec1:
        conv = rec1.conversation("ok")
        with conv.turn("hello"):
            with conv.model_call({"messages": [{"role": "user", "content": "hello"}]}) as call:
                call.done({"content": "world"})
    with AgentRecorder(shared) as rec2:
        conv2 = rec2.conversation("fail")
        with conv2.turn("drop"):
            with conv2.model_call({"messages": [{"role": "user", "content": "go"}]}) as call2:
                call2.done({"content": "call"})
                call2.choice("unanswered", {})

    assert rec1.run_id and rec2.run_id and rec1.run_id != rec2.run_id

    # run_id= selects an explicit run identically to run=.
    assert assert_evidence(shared, run_id=rec1.run_id)["scope"]["run_id"] == rec1.run_id
    assert assert_evidence(shared, run=rec1.run_id, run_id=rec1.run_id)["scope"]["run_id"] == rec1.run_id
    with pytest.raises(AssertionError, match="VERDICT: FAIL"):
        assert_evidence(shared, run_id=rec2.run_id)

    # Conflicting run= and run_id= raise ValueError in either order.
    with pytest.raises(ValueError, match="Conflicting run and run_id"):
        assert_evidence(shared, run=rec1.run_id, run_id=rec2.run_id)
    with pytest.raises(ValueError, match="Conflicting run and run_id"):
        assert_evidence(shared, run=rec2.run_id, run_id=rec1.run_id)

    # Non-string run_id on a file path preserves inspect.gate invalid_run_id error.
    with pytest.raises(EvidenceReadError) as bad_type:
        assert_evidence(shared, run_id=7)
    assert bad_type.value.reason == "invalid_run_id"

    # Bound recorder accepts matching run_id=, rejects mismatched run_id= or conflicting pair, and disabled stays recording_disabled.
    assert assert_evidence(rec1, run_id=rec1.run_id)["scope"]["run_id"] == rec1.run_id
    assert assert_evidence(rec1, run=rec1.run_id, run_id=rec1.run_id)["scope"]["run_id"] == rec1.run_id
    for kwargs in ({"run_id": rec2.run_id}, {"run_id": 7}, {"run": rec1.run_id, "run_id": rec2.run_id}):
        with pytest.raises(ValueError):
            assert_evidence(rec1, **kwargs)
    disabled = AgentRecorder(shared, enabled=False)
    with pytest.raises(EvidenceReadError) as disabled_err:
        assert_evidence(disabled, run_id=rec1.run_id)
    assert disabled_err.value.reason == "recording_disabled"
