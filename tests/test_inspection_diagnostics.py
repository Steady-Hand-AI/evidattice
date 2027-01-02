"""Public diagnostics distinguish declarations, comparisons and missing facts.

SQL mutations are explicitly damaged reader inputs, never capture controls.
"""
from contextlib import closing
import json
import sqlite3
import subprocess
import sys

import pytest

from evidattice import Recorder, inspect


COVERAGE = {"producers": {"model": "test.model", "host": "test.host", "mcp": "test.mcp"}, "model_complete": True}


def observe(recorder, kind, payload, **facts):
    result = recorder.observe(kind, scope=recorder.capture_scope(), payload=payload, facts=facts)
    assert result.status == "accepted", result
    return result


def recording(tmp_path, capture="content", prepared="Tool result: 42", submitted="Tool result: 42", comparisons=True,
              *, replay=False, uncertainty=None):
    path = tmp_path / "recording.sqlite"
    recorder = Recorder(path, capture=capture, coverage=COVERAGE, comparisons=comparisons)
    run_id = recorder.capture_scope().run_id
    try:
        with recorder.turn("Prepare a result"):
            first = observe(recorder, "model.request", {"messages": []}, messages=[])
            decision = observe(recorder, "model.tool_call", {}, name="answer", model_call_id=first.model_call_id)
            observe(recorder, "model.response", {"answer": None}, model_call_id=first.model_call_id)
            sources = []
            for _ in range(2):
                start = recorder.start_operation(scope=recorder.capture_scope(), client_id="test", method="tools/call", name="answer", arguments={})
                assert start.status == "accepted"
                end = recorder.finish_operation(start.ticket, status="ok", result="42", text_paths=[""])
                assert end.status == "accepted"
                sources.append(end)
            prep = observe(recorder, "host.tool_result", prepared,
                           sources=[{"event_id": result.event_id} for result in sources], text_paths=[""])
            message = {"role": "tool", "content": submitted}
            binding = {"bindings": [{"decision_event_id": decision.event_id, "pointer": "/content",
                                      "result_event_id": sources[0].event_id, "text_paths": [""]}]}
            if replay:
                witness = observe(recorder, "model.request", {"messages": [{"role": "user", "content": "Context"}, message]},
                                  messages=[{"bindings": []}, binding])
                observe(recorder, "model.response", {}, model_call_id=witness.model_call_id)
            messages, annotations = [message], [binding]
            if replay:
                messages.append({"role": "user", "content": "Other context"})
                annotations.append({"bindings": []})
            unresolved = {"pointer": "/content", "reason": "capture_unavailable"}
            if uncertainty == "selected":
                binding["unresolved"] = [unresolved]
            elif uncertainty == "unrelated":
                messages.append({"role": "tool", "content": "Other unavailable result"})
                annotations.append({"bindings": None, "unresolved": [unresolved]})
            request = observe(recorder, "model.request", {"messages": messages}, messages=annotations,
                              insertions=[{"source_event_id": prep.event_id, "target_pointer": "/messages/0/content", "content": submitted}])
            observe(recorder, "model.response", {"answer": "Done"}, model_call_id=request.model_call_id)
        turn_id = request.turn_id
    finally:
        closed = recorder.close()
        assert closed.portable and closed.writer_stopped
    return path, run_id, turn_id, prep.event_id, request.event_id, sources


def mutate(path, sql, params=()):
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(sql, params)
        connection.commit()


def preparation(path, run):
    result = inspect.diagnose(path, run)
    assert result["ok"], result
    assert result["format"] == "mfr.diagnose/1"
    assert result["data"]["whole_run_verdict"] == "not_evaluated"
    assert len(result["data"]["preparations"]) == 1
    return result["data"]["preparations"][0]


@pytest.mark.parametrize("capture", ["content", "metadata"])
def test_preparation_matches_original_tokens_without_excusing_raw_mismatch(tmp_path, capture):
    path, run, turn, *_ = recording(tmp_path, capture)
    before = path.read_bytes()
    original = inspect.explain(path, run, turn)
    result = preparation(path, run)
    assert result["state"] == "matches" and result["prepared_text_equal"] is True
    assert result["raw_text_equal"] is False
    assert result["source_count"] == 2 and result["unavailable_sources"] == 0
    assert result["semantic_equivalence"] == "not_verified"
    assert original == inspect.explain(path, run, turn)
    assert original["data"]["flags"]["text_mismatch"] is True
    assert before == path.read_bytes()
    codes = {item["code"] for item in inspect.diagnose(path)["data"]["diagnostics"]}
    assert ("content_omitted" in codes) is (capture == "metadata")


@pytest.mark.parametrize("capture", ["content", "metadata"])
def test_declared_insertion_is_not_prepared_equality(tmp_path, capture):
    path, run, *_ = recording(tmp_path, capture, prepared="The answer is 42.", submitted="The answer is 999.")
    result = preparation(path, run)
    assert result["state"] == "differs" and result["prepared_text_equal"] is False
    assert result["raw_text_equal"] is False


@pytest.mark.parametrize("capture", ["content", "metadata"])
@pytest.mark.parametrize("uncertainty", ["selected", "unrelated"])
def test_explicit_unresolved_annotation_only_blocks_its_selected_occurrence(tmp_path, capture, uncertainty):
    path, run, *_ = recording(tmp_path, capture, uncertainty=uncertainty)
    result = preparation(path, run)
    if uncertainty == "selected":
        assert result["state"] == "unknown" and result["prepared_text_equal"] is None
        assert result["reason"] == "unresolved_answer_diagnostics"
    else:
        assert result["state"] == "matches" and result["prepared_text_equal"] is True
    assert any(item["code"] == "unknown_binding" for item in inspect.diagnose(path)["data"]["diagnostics"])


@pytest.mark.parametrize("capture", ["content", "metadata"])
@pytest.mark.parametrize("endpoint", ["request", "witness"])
@pytest.mark.parametrize("diagnostic", ["selected", "unrelated", "omitted-answers", "omitted-identities", "identity", "malformed"])
def test_replayed_preparation_checks_current_and_original_witness_uncertainty(tmp_path, capture, endpoint, diagnostic):
    path, run, turn, prep, request, *_ = recording(tmp_path, capture, replay=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        link = connection.execute("SELECT * FROM links WHERE relation='answers'").fetchone()
        assert link["witness_event_id"] != request
        assert link["target_pointer"] == "/messages/1/content"
        event_id = request if endpoint == "request" else link["witness_event_id"]
        index = 0 if endpoint == "request" else 1
        details = json.loads(connection.execute("SELECT details_json FROM events WHERE event_id=?", (event_id,)).fetchone()[0])
        if diagnostic in {"selected", "unrelated"}:
            pointer = "/messages/" + str(index if diagnostic == "selected" else 1 - index) + "/content"
            details["unresolved_answers"] = [{"pointer": pointer, "reason": "capture_unavailable"}]
        elif diagnostic == "omitted-answers":
            details["unresolved_answers_omitted_count"] = 1
        elif diagnostic == "omitted-identities":
            details["message_identity_unavailable_omitted_count"] = 1
        elif diagnostic == "identity":
            details["message_identity_unavailable"] = [{"message_index": index, "reason": "unresolved_bindings"}]
        else:
            details["unresolved_answers"] = [{"reason": "missing_location"}]
        connection.execute("UPDATE events SET details_json=? WHERE event_id=?", (json.dumps(details), event_id))
        connection.commit()
    result = preparation(path, run)
    if diagnostic == "unrelated":
        assert result["state"] == "matches" and result["prepared_text_equal"] is True
    else:
        assert result["state"] == "unknown" and result["prepared_text_equal"] is None
        assert result["reason"]


@pytest.mark.parametrize("capture", ["content", "metadata"])
@pytest.mark.parametrize("damage", ["missing-source", "wrong-order", "wrong-authority", "missing-prepared", "wrong-kind", "wrong-run", "bad-pointer", "missing-artifact"])
def test_invalid_endpoint_or_any_source_never_earns_positive_explanation(tmp_path, capture, damage):
    path, run, turn, prep, request, sources = recording(tmp_path, capture)
    other = sources[1].event_id  # The unselected second source must also be checked.
    if damage == "missing-source":
        mutate(path, "UPDATE links SET source_event_id='absent' WHERE relation='transformed_from' AND source_event_id=?", (other,))
    elif damage == "wrong-order":
        mutate(path, "UPDATE events SET sequence=99999 WHERE event_id=?", (other,))
    elif damage == "wrong-authority":
        mutate(path, "UPDATE events SET provenance='imported' WHERE event_id=?", (other,))
    elif damage == "missing-prepared":
        mutate(path, "DELETE FROM events WHERE event_id=?", (prep,))
    elif damage == "wrong-kind":
        mutate(path, "UPDATE events SET kind='model.response' WHERE event_id=?", (prep,))
    elif damage == "wrong-run":
        mutate(path, "UPDATE events SET run_id='other-run' WHERE event_id=?", (other,))
    elif damage == "bad-pointer":
        mutate(path, "UPDATE links SET target_pointer='/messages/9/content' WHERE relation='inserted_into'")
    else:
        mutate(path, "DELETE FROM artifacts WHERE artifact_id=(SELECT payload_ref FROM events WHERE event_id=?)", (other,))
    result = preparation(path, run)
    assert result["state"] == "unknown" and result["prepared_text_equal"] is None
    assert result["reason"]


@pytest.mark.parametrize("field,value", [("scope", "another-run"), ("projection", "unknown/1"), ("basis", "retained"), ("value", "bad")])
def test_incompatible_prepared_tokens_are_unknown(tmp_path, field, value):
    path, run, turn, prep, *_ = recording(tmp_path, "metadata")
    with closing(sqlite3.connect(path)) as connection:
        details = json.loads(connection.execute("SELECT details_json FROM events WHERE event_id=?", (prep,)).fetchone()[0])
        details["result_text_digest"][field] = value
        connection.execute("UPDATE events SET details_json=? WHERE event_id=?", (json.dumps(details), prep))
        connection.commit()
    result = preparation(path, run)
    assert result["state"] == "unknown" and result["prepared_text_equal"] is None


def test_disabled_comparisons_cannot_be_excused_by_metadata(tmp_path):
    path, run, *_ = recording(tmp_path, "metadata", comparisons=False)
    assert preparation(path, run)["state"] == "unknown"


def test_bounded_doctor_reports_cutoffs_not_success_verdict(tmp_path):
    path, run, *_ = recording(tmp_path)
    result = inspect.diagnose(path, limit=1)
    assert result["ok"]
    assert result["data"]["evaluated_events"] == 1
    assert result["data"]["events_remaining"] is True
    assert any(item["code"] == "event_limit" for item in result["cutoffs"])
    assert result["data"]["whole_run_verdict"] == "not_evaluated"
    for budget in (1024, 2048, 4096):
        small = inspect.diagnose(path, max_output_bytes=budget)
        assert len(json.dumps(small, ensure_ascii=False, separators=(",", ":")).encode()) <= budget
        if small["ok"]:
            assert small["data"]["whole_run_verdict"] == "not_evaluated"


def test_recorded_loss_unknown_binding_and_storage_remain_distinct(tmp_path):
    path, run, turn, prep, request, *_ = recording(tmp_path)
    mutate(path, "UPDATE runs SET writer_errors=1,dropped_events=2")
    with closing(sqlite3.connect(path)) as connection:
        details = json.loads(connection.execute("SELECT details_json FROM events WHERE event_id=?", (request,)).fetchone()[0])
        details["unresolved_answers"] = [{"pointer": "/messages/0/content", "reason": "binding_key_missing"}]
        connection.execute("UPDATE events SET details_json=? WHERE event_id=?", (json.dumps(details), request))
        connection.commit()
    items = inspect.diagnose(path)["data"]["diagnostics"]
    codes = {item["code"] for item in items}
    assert {"writer_failure", "capture_rejected", "unknown_binding"} <= codes
    binding = next(item for item in items if item["code"] == "unknown_binding")
    assert binding["location"]["pointer"] == "/messages/0/content"
    assert binding["location"]["recorded_reason"] == "binding_key_missing"
    assert "same explicit message key" in binding["hint"]


def test_later_missing_source_is_not_hidden_by_a_sample_of_omissions(tmp_path):
    path, run, turn, prep, request, sources = recording(tmp_path, "metadata")
    with closing(sqlite3.connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        source = dict(connection.execute("SELECT * FROM links WHERE relation='transformed_from' LIMIT 1").fetchone())
        for index in range(15):
            row = {**source, "link_id": "later-source-" + str(index), "source_event_id": "absent-" + str(index)}
            connection.execute("INSERT INTO links(" + ",".join(row) + ") VALUES(" + ",".join("?" for _ in row) + ")", tuple(row.values()))
        connection.commit()
    result = preparation(path, run)
    assert result["state"] == "unknown"
    assert result["source_count"] == 17 and result["unavailable_sources"] == 15


def test_timeout_is_not_partial_success(tmp_path, monkeypatch):
    from evidattice import _inspect_common
    path, *_ = recording(tmp_path)
    def expire(self):
        raise _inspect_common.InspectionError("query_timeout", "deadline_expired", "The inspection deadline expired.")
    monkeypatch.setattr(_inspect_common.Context, "check_deadline", expire)
    result = inspect.diagnose(path)
    assert not result["ok"] and result["data"] is None
    assert result["format"] == "mfr.diagnose/1" and result["error"]["code"] == "query_timeout"


def test_empty_run_and_unknown_selected_turn(tmp_path):
    path = tmp_path / "empty.sqlite"
    recorder = Recorder(path, capture="metadata", coverage=COVERAGE)
    recorder.close()
    report = inspect.diagnose(path)
    assert report["ok"] and report["data"]["evaluated_events"] == 0
    assert report["data"]["whole_run_verdict"] == "not_evaluated"
    for command in ("doctor", "explain"):
        output = cli(tmp_path, command, path, "--last")
        assert output.returncode == 1 and "no_turns" in output.stdout
    report = inspect.diagnose(path, turn_id="missing")
    assert not report["ok"] and report["error"]["code"] == "unknown_turn"


def cli(tmp_path, *arguments):
    result = subprocess.run([sys.executable, "-I", "-B", "-m", "evidattice", *map(str, arguments)],
                            cwd=tmp_path, capture_output=True, text=True, timeout=20)
    assert result.stderr == ""
    return result


def test_installed_text_and_doctor_routes_with_latest_turn(tmp_path):
    path, run, turn, *_ = recording(tmp_path)
    for command in (("turns", path, "--last", "--text"), ("explain", path, "--last", "--text")):
        output = cli(tmp_path, *command)
        assert output.returncode == 0 and turn in output.stdout
        assert not output.stdout.startswith("{")
    result = cli(tmp_path, "doctor", path, "--last")
    assert result.returncode == 0
    assert "prepared text matches submitted text" in result.stdout
    assert "semantic equivalence not verified" in result.stdout
    assert "not a whole-run verdict" in result.stdout
    data = cli(tmp_path, "doctor", path, "--json")
    assert data.returncode == 0 and json.loads(data.stdout) == inspect.diagnose(path)
    old = cli(tmp_path, "turns", path)
    assert json.loads(old.stdout) == inspect.find_turns(path, run)


def test_last_selection_defaults_to_latest_run_and_honors_explicit_run(tmp_path):
    path, run, turn, *_ = recording(tmp_path)
    mutate(path, "INSERT INTO runs(run_id,started_at,environment_json,policy_json,coverage_json) VALUES('other','later','{}','{}','{}')")
    result = inspect.diagnose(path)
    assert result["ok"] and result["scope"]["run_id"] == "other" and result["data"]["evaluated_events"] == 0
    turns_latest = cli(tmp_path, "turns", path, "--last")
    assert turns_latest.returncode == 0
    parsed_turns = json.loads(turns_latest.stdout)
    assert parsed_turns["scope"]["run_id"] == "other" and parsed_turns["data"]["items"] == []
    for command in ("doctor", "explain"):
        no_turns = cli(tmp_path, command, path, "--last")
        assert no_turns.returncode == 1 and "no_turns" in no_turns.stdout
    for command in ("doctor", "explain", "turns"):
        explicit = cli(tmp_path, command, path, "--run", run, "--last")
        assert explicit.returncode == 0 and run in explicit.stdout

    # Appending a real second run with its own turn defaults all readers to run 2.
    appended = tmp_path / "appended.sqlite"
    recorder1 = Recorder(appended, capture="metadata", coverage=COVERAGE)
    try:
        with recorder1.turn("run 1") as t1:
            run1, turn1 = recorder1.capture_scope().run_id, t1.receipt.turn_id
    finally:
        assert recorder1.close().portable
    recorder2 = Recorder(appended, capture="metadata", coverage=COVERAGE)
    try:
        with recorder2.turn("run 2") as t2:
            run2, turn2 = recorder2.capture_scope().run_id, t2.receipt.turn_id
    finally:
        assert recorder2.close().portable
    for command in ("turns", "explain"):
        latest = json.loads(cli(tmp_path, command, appended, "--last").stdout)
        assert latest["ok"] and latest["scope"]["run_id"] == run2
        historical = json.loads(cli(tmp_path, command, appended, "--run", run1, "--last").stdout)
        assert historical["ok"] and historical["scope"]["run_id"] == run1
    doc_latest = json.loads(cli(tmp_path, "doctor", appended, "--last", "--json").stdout)
    assert doc_latest["ok"] and doc_latest["scope"] == {"run_id": run2, "turn_id": turn2}
    doc_hist = json.loads(cli(tmp_path, "doctor", appended, "--run", run1, "--last", "--json").stdout)
    assert doc_hist["ok"] and doc_hist["scope"] == {"run_id": run1, "turn_id": turn1}

    # Zero-run database fails cleanly with no_runs.
    mutate(appended, "DELETE FROM events")
    mutate(appended, "DELETE FROM turns")
    mutate(appended, "DELETE FROM artifacts")
    mutate(appended, "DELETE FROM runs")
    empty_diag = inspect.diagnose(appended)
    assert not empty_diag["ok"] and empty_diag["format"] == "mfr.diagnose/1"
    assert empty_diag["error"]["reason"] == "no_runs"
    for command in ("doctor", "explain", "turns"):
        empty_cli = cli(tmp_path, command, appended, "--last")
        assert empty_cli.returncode == 1 and "no_runs" in empty_cli.stdout


def test_latest_matching_turn_is_explicit_and_old_order_is_preserved(tmp_path):
    path, run, turn, *_ = recording(tmp_path)
    with closing(sqlite3.connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        row = dict(connection.execute("SELECT * FROM turns LIMIT 1").fetchone())
        row.update(turn_id="latest-turn", started_at="9999", host_outcome="other")
        connection.execute("INSERT INTO turns(" + ",".join(row) + ") VALUES(" + ",".join("?" for _ in row) + ")", tuple(row.values()))
        connection.commit()
    assert inspect.find_turns(path, run, last=True)["data"]["items"][0]["turn"]["turn_id"] == "latest-turn"
    assert inspect.find_turns(path, run)["data"]["items"][0]["turn"]["turn_id"] == turn
    assert inspect.find_turns(path, run, last=True, filters={"host_outcome": "returned"})["data"]["items"][0]["turn"]["turn_id"] == turn
    refused = cli(tmp_path, "turns", path, "--last", "--cursor", "invalid")
    assert refused.returncode == 1 and json.loads(refused.stdout)["error"]["reason"] == "invalid_last"


def test_text_controls_are_escaped_and_cutoffs_are_visible(tmp_path):
    path, run, turn, *_ = recording(tmp_path)
    mutate(path, "UPDATE turns SET started_at=?", ("\x1b[31mLABEL" * 200,))
    output = cli(tmp_path, "turns", path, "--last", "--text", "--max-output-bytes", "2048")
    assert output.returncode == 0
    assert "\x1b" not in output.stdout and "CUTOFF" in output.stdout
    assert len(output.stdout.encode()) <= 2048


def test_usage_messages_for_a_command_without_options_and_for_two_selectors(tmp_path):
    path = tmp_path / "usage.sqlite"
    Recorder(path, capture="metadata", coverage=COVERAGE).close()
    output = cli(tmp_path, "schema", "EXTRA_PROBE")
    message = json.loads(output.stdout)["error"]["message"]
    assert output.returncode == 1 and "takes no options" in message and "EXTRA_PROBE" not in output.stdout
    output = cli(tmp_path, "doctor", path, "--turn", "t_probe", "--last")
    message = json.loads(output.stdout)["error"]["message"]
    assert output.returncode == 1 and "--turn" in message and "--last" in message and "t_probe" not in output.stdout


def test_gate_text_drops_the_proxy_caveat_only_when_model_and_host_coverage_passed(tmp_path):
    """A coverage item that is missing or not passed keeps the caveat."""
    import copy

    from evidattice._inspect_text import render
    caveat = "MCP-only proxy evidence cannot establish this verdict."
    path, run, *_ = recording(tmp_path)
    result = inspect.gate(path, run, expect=("model", "host", "mcp"), min_activity={"answer_occurrences": 1})
    statuses = {item["id"]: item["status"] for item in result["data"]["items"]}
    assert statuses["coverage.model"] == statuses["coverage.host"] == "pass"
    assert caveat not in render(result)
    for name in ("coverage.model", "coverage.host"):
        absent = copy.deepcopy(result)
        absent["data"]["items"] = [item for item in absent["data"]["items"] if item["id"] != name]
        assert caveat in render(absent), name + " absent"
        unknown = copy.deepcopy(result)
        next(item for item in unknown["data"]["items"] if item["id"] == name)["status"] = "unknown"
        assert caveat in render(unknown), name + " unknown"


def test_model_call_detail_text_survives_a_failed_overview_read(tmp_path, monkeypatch, capsys):
    """The extra read that numbers the call cannot break the detail view."""
    from evidattice import cli
    from evidattice._inspect_common import InspectionError
    path, run, turn, *_ = recording(tmp_path)
    call_id = inspect.explain(path, run, turn)["data"]["calls"][0]["model_call_id"]
    real, calls = inspect.explain, []

    def explain(*args, **kwargs):
        calls.append(kwargs.get("model_call_id", args[3] if len(args) > 3 else None))
        if len(calls) > 1:
            raise InspectionError("deadline_exceeded", "deadline", "probe")
        return real(*args, **kwargs)

    monkeypatch.setattr(inspect, "explain", explain)
    monkeypatch.setattr(sys, "argv", ["evidattice", "explain", str(path), "--run", run, "--turn", turn,
                                      "--model-call", call_id, "--text"])
    assert cli.main() == 0
    output = capsys.readouterr().out
    assert len(calls) == 2 and "Model call " + json.dumps(call_id) in output


def test_usage_message_failure_falls_back_to_the_generic_message(monkeypatch, capsys):
    """A failure while wording a usage error still yields the fixed invalid_cli result."""
    from evidattice import cli

    def broken(parser, message):
        raise RuntimeError("probe")

    monkeypatch.setattr(cli, "_usage_message", broken)
    monkeypatch.setattr(sys, "argv", ["evidattice", "runs"])
    assert cli.main() == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert (error["code"], error["reason"]) == ("invalid_request", "invalid_cli")
    assert error["message"] == "The command or its arguments are invalid; use evidattice --help for the supported syntax."


def test_doctor_reports_unanswered_decision_and_respects_refuse_defer_and_turn_scope(tmp_path):
    path = tmp_path / "decisions.sqlite"
    recorder = Recorder(path, capture="content", coverage=COVERAGE)
    run_id = recorder.capture_scope().run_id
    try:
        with recorder.turn("turn1-accounted", conversation_id="conv") as t1:
            req1 = observe(recorder, "model.request", {"messages": []}, messages=[])
            d_ans = observe(recorder, "model.tool_call", {}, name="a", model_call_id=req1.model_call_id)
            d_ref = observe(recorder, "model.tool_call", {}, name="b", model_call_id=req1.model_call_id)
            d_def = observe(recorder, "model.tool_call", {}, name="c", model_call_id=req1.model_call_id)
            observe(recorder, "model.response", {}, model_call_id=req1.model_call_id)
            with recorder.dispatch(action="local", name="a", arguments={}, decision_event_ids=[d_ans.event_id]):
                res_a = observe(recorder, "host.tool_result", "ok", sources=[], text_paths=[""])
            with recorder.dispatch(action="refuse", name="b", arguments={}, decision_event_ids=[d_ref.event_id]):
                pass
            with recorder.dispatch(action="defer", name="c", arguments={}, decision_event_ids=[d_def.event_id]):
                pass
            req2 = observe(recorder, "model.request", {"messages": [{"role": "tool", "content": "ok"}]}, messages=[{"bindings": [
                {"decision_event_id": d_ans.event_id, "result_event_id": res_a.event_id, "pointer": "/content", "text_paths": [""]},
            ]}])
            observe(recorder, "model.response", {}, model_call_id=req2.model_call_id)
            turn1_id = t1.receipt.turn_id
        with recorder.turn("turn2-dropped", conversation_id="conv") as t2:
            req3 = observe(recorder, "model.request", {"messages": []}, messages=[])
            d_drop = observe(recorder, "model.tool_call", {}, name="dropped", model_call_id=req3.model_call_id)
            observe(recorder, "model.response", {}, model_call_id=req3.model_call_id)
            turn2_id = t2.receipt.turn_id
    finally:
        assert recorder.close().portable

    full = inspect.diagnose(path, run_id)
    assert full["ok"]
    unanswered = [item for item in full["data"]["diagnostics"] if item["code"] == "unanswered_decision"]
    assert len(unanswered) == 1
    assert unanswered[0]["location"] == {
        "run_id": run_id,
        "turn_id": turn2_id,
        "event_id": d_drop.event_id,
        "model_call_id": req3.model_call_id,
        "decision_id": d_drop.decision_id,
    }
    assert not any(item["code"] == "unanswered_decision"
                   for item in inspect.diagnose(path, run_id, turn_id=turn1_id)["data"]["diagnostics"])
    t2_diag = inspect.diagnose(path, run_id, turn_id=turn2_id)
    assert [item["code"] for item in t2_diag["data"]["diagnostics"]] == ["unanswered_decision"]


def test_doctor_observed_wording_empty_cutoff_path_and_unattributed_metadata(tmp_path):
    from evidattice._inspect_text import render

    path, run, turn, prep, request, _ = recording(tmp_path)
    with closing(sqlite3.connect(path)) as connection:
        details = json.loads(connection.execute("SELECT details_json FROM events WHERE event_id=?", (request,)).fetchone()[0])
        details["unresolved_answers"] = [{"pointer": "/messages/0/content", "reason": "binding_key_missing"}]
        details["insertion_diagnostics"] = [{"pointer": "/messages/0/content", "reason": "insertion_unavailable"}]
        details["message_identity_unavailable"] = [{"message_index": 0, "reason": "unresolved_bindings"}]
        connection.execute("UPDATE events SET details_json=? WHERE event_id=?", (json.dumps(details), request))
        connection.commit()

    full = inspect.diagnose(path, run)
    by_code = {item["code"]: item["observed"] for item in full["data"]["diagnostics"]}
    assert by_code["unknown_binding"] == "The request records unresolved answers."
    assert by_code["preparation_unavailable"] == "The request records unresolved insertion diagnostics."
    assert by_code["message_identity_unavailable"] == "The request records unavailable message identity."
    full_text = render(full)
    assert "unresolved unresolved" not in full_text

    # Empty-path event_limit cutoff omits ' at ""' in text while keeping JSON cutoffs intact.
    limited = inspect.diagnose(path, run, limit=1)
    assert any(c["code"] == "event_limit" and c["path"] == "" for c in limited["cutoffs"])
    limited_text = render(limited)
    assert 'CUTOFF: "event_limit"\n' in limited_text
    assert ' at ""' not in limited_text

    # Non-empty cutoff path stays rendered with ' at "<path>"'.
    mutate(path, "UPDATE runs SET started_at=?", ("x" * 600,))
    long_res = inspect.diagnose(path, run, limit=1)
    assert any(c["code"] == "string_limit" and c["path"] == "/run/started_at" for c in long_res["cutoffs"])
    long_text = render(long_res)
    assert 'CUTOFF: "string_limit" at "/run/started_at"' in long_text
    assert 'CUTOFF: "event_limit"\n' in long_text and ' at ""' not in long_text

    # Unattributed proxy operation includes operation name and status alongside operation_id and event_id.
    proxy_path = tmp_path / "proxy-meta.sqlite"
    proxy_rec = Recorder(
        proxy_path, capture="metadata",
        coverage={"producers": {"model": None, "host": None, "mcp": "mfr.proxy"}, "model_complete": False},
    )
    try:
        op1 = proxy_rec.start_operation(scope=proxy_rec.capture_scope(), client_id="c", method="tools/call", name="search", arguments={})
        assert op1.status == "accepted"
        assert proxy_rec.finish_operation(op1.ticket, status="tool_error", result="boom").status == "accepted"
        op2 = proxy_rec.start_operation(scope=proxy_rec.capture_scope(), client_id="c", method="tools/call", name="missing_row", arguments={})
        assert op2.status == "accepted"
        assert proxy_rec.finish_operation(op2.ticket, status="ok", result="ok").status == "accepted"
    finally:
        assert proxy_rec.close().portable
    mutate(proxy_path, "DELETE FROM operations WHERE operation_id=?", (op2.operation_id,))
    proxy_diag = inspect.diagnose(proxy_path)
    unattr = [item for item in proxy_diag["data"]["diagnostics"] if item["code"] == "unattributed_operation"]
    assert len(unattr) == 2
    loc1, loc2 = unattr[0]["location"], unattr[1]["location"]
    assert loc1["event_id"] == op1.event_id and loc1["operation_id"] == op1.operation_id
    assert loc1["name"] == "search" and loc1["status"] == "tool_error"
    assert "payload_ref" not in loc1 and "result_payload_ref" not in loc1
    assert loc2["event_id"] == op2.event_id and loc2["operation_id"] == op2.operation_id
    assert "name" not in loc2 and "status" not in loc2
    assert "payload_ref" not in loc2 and "result_payload_ref" not in loc2

    # Content-retained 0-turn proxy recording exposes payload_ref and result_payload_ref metadata IDs without body leaks.
    content_proxy = tmp_path / "proxy-content.sqlite"
    req_secret = "PROXY_REQ_ARG_SECRET"
    res_secret = "PROXY_RES_BODY_SECRET"
    c_rec = Recorder(
        content_proxy, capture="content",
        coverage={"producers": {"model": None, "host": None, "mcp": "mfr.proxy"}, "model_complete": False},
    )
    try:
        op_c = c_rec.start_operation(scope=c_rec.capture_scope(), client_id="c", method="tools/call",
                                     name="fetch", arguments={"token": req_secret})
        assert op_c.status == "accepted"
        assert c_rec.finish_operation(op_c.ticket, status="ok", result={"body": res_secret}).status == "accepted"
    finally:
        assert c_rec.close().portable
    c_diag = inspect.diagnose(content_proxy)
    assert c_diag["ok"]
    assert req_secret not in json.dumps(c_diag) and res_secret not in json.dumps(c_diag)
    c_loc = next(item["location"] for item in c_diag["data"]["diagnostics"] if item["code"] == "unattributed_operation")
    assert "payload_ref" in c_loc and "result_payload_ref" in c_loc
    req_payload = inspect.payload(content_proxy, artifact_id=c_loc["payload_ref"])
    res_payload = inspect.payload(content_proxy, artifact_id=c_loc["result_payload_ref"])
    assert req_payload["ok"] and req_secret in req_payload["data"]["text"]
    assert res_payload["ok"] and res_secret in res_payload["data"]["text"]
