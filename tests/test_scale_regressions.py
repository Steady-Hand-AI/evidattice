"""SDK-independent scaling contracts: ownership, occurrence truth and bounded reads."""
from contextlib import closing, contextmanager
import hashlib
import inspect as signatures
import json
import sqlite3
import sys
import threading
from types import SimpleNamespace

import pytest
from pytest_check import check

from evidattice import Recorder, inspect as reader
from evidattice import _inspect_common as common
from evidattice import _inspect_relations as relations
from evidattice import _storage, cli


COVERAGE = {"producers": {"model": "scale.model", "host": "scale.host", "mcp": "scale.mcp"},
            "model_complete": True}


def _accepted(value):
    assert value.status == "accepted", value
    return value


def _observe(recorder, kind, payload, **facts):
    return _accepted(recorder.observe(kind, scope=recorder.capture_scope(), payload=payload, facts=facts))


def _drain(recorder):
    with recorder._condition:
        assert recorder._condition.wait_for(lambda: recorder._ordinary_slots == 0 and not recorder._pending, timeout=5), "writer did not drain"


@contextmanager
def _recording(path, **limits):
    recorder = Recorder(path, capture="content", coverage=COVERAGE, limits=limits)
    try:
        yield recorder
    finally:
        result = recorder.close()
        assert result.writer_stopped, result


def _seed(recorder):
    """Commit genuine reference sources; no fabricated pending/cache metadata."""
    request = _observe(recorder, "model.request", {"messages": []}, messages=[])
    _drain(recorder)
    decision = _observe(recorder, "model.tool_call", {"arguments": {}}, name="echo", model_call_id=request.model_call_id)
    _drain(recorder)
    _observe(recorder, "model.response", {}, model_call_id=request.model_call_id)
    _drain(recorder)
    with recorder.dispatch(action="execute", name="echo", arguments={}, decision_event_ids=[decision.event_id]) as dispatch:
        _accepted(dispatch.receipt)
        _drain(recorder)
        start = _accepted(recorder.start_operation(scope=recorder.capture_scope(), client_id="client", method="tools/call",
                                                    arguments={}, decision_id=decision.decision_id, link_basis="host_hook"))
        _drain(recorder)
        end = _accepted(recorder.finish_operation(start.ticket, status="ok", result="answer", text_paths=[""], resolution="local"))
        _drain(recorder)
    return request, decision, dispatch.receipt, end


class _TrackedReader:
    """Test-owned wrapper of a real connection, recording creator/close threads."""
    def __init__(self, native, action=None, close_failure=False):
        self.native = native
        self.creator = threading.get_ident()
        self.closer = None
        self.closed = False
        self.action = action
        self.close_failure = close_failure
        self.close_calls = 0

    @property
    def row_factory(self):
        return self.native.row_factory

    @row_factory.setter
    def row_factory(self, value):
        self.native.row_factory = value

    def execute(self, *args, **kwargs):
        if self.action is not None:
            self.action(self, args)
        return self.native.execute(*args, **kwargs)

    def close(self):
        self.close_calls += 1
        self.closer = threading.get_ident()
        if self.close_failure and self.close_calls == 1:
            raise sqlite3.OperationalError("one-time owned close failure")
        self.native.close()
        self.closed = True


@contextmanager
def _track_readers(monkeypatch, action=None, close_failure=False):
    opened = []
    original = _storage.connect
    def connect(*args, **kwargs):
        native = original(*args, **kwargs)
        if kwargs.get("readonly"):
            native = _TrackedReader(native, action, close_failure)
            opened.append(native)
        return native
    with monkeypatch.context() as patch:
        patch.setattr(_storage, "connect", connect)
        yield opened


def _read(path, sql, parameters=()):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(sql, parameters).fetchall()


@contextmanager
def _context(path, run_id):
    ctx = common.Context("check", {"run_id": run_id})
    common.open_read(ctx, path.resolve())
    try:
        yield ctx
    finally:
        ctx.connection.rollback()
        ctx.connection.close()


def _write_artifact(connection, identity, value):
    body = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    raw = body.encode()
    connection.execute("UPDATE artifacts SET body_text=?,stored_sha256=?,stored_bytes=? WHERE artifact_id=?",
                       (body, hashlib.sha256(raw).hexdigest(), len(raw), identity))


def _history(path, rounds=20):
    """Actual, fully annotated host observations, with repeated linked history."""
    requests, decisions, results = [], [], []
    messages, annotations = [{"role": "user", "content": "start"}], [{"bindings": []}]
    with _recording(path) as recorder:
        with recorder.turn("history") as turn:
            for index in range(rounds):
                request = _observe(recorder, "model.request", {"messages": messages}, messages=annotations)
                decision = _observe(recorder, "model.tool_call", {"arguments": {"i": index}},
                                    name="echo", model_call_id=request.model_call_id)
                _observe(recorder, "model.response", {}, model_call_id=request.model_call_id)
                with recorder.dispatch(action="execute", name="echo", arguments={"i": index},
                                       decision_event_ids=[decision.event_id]):
                    start = _accepted(recorder.start_operation(scope=recorder.capture_scope(), client_id="client",
                        method="tools/call", name="echo", arguments={"i": index}, decision_id=decision.decision_id,
                        link_basis="host_hook"))
                    text = "answer " + str(index)
                    end = _accepted(recorder.finish_operation(start.ticket, status="ok", result=text,
                                                               text_paths=[""], resolution="local"))
                _drain(recorder)
                messages += [{"role": "assistant", "content": "call " + str(index)}, {"role": "tool", "content": text}]
                annotations += [{"bindings": []}, {"bindings": [{"decision_event_id": decision.event_id,
                    "pointer": "/content", "result_event_id": end.event_id, "text_paths": [""]}]}]
                requests.append(request.event_id)
                decisions.append(decision.event_id)
                results.append(end.event_id)
        run_id = recorder.capture_scope().run_id
    assert _read(path, "PRAGMA integrity_check")[0][0] == "ok"
    assert _read(path, "SELECT close_state,dropped_events,writer_errors FROM runs")[0][:] == ("clean", 0, 0)
    return {"run": run_id, "turn": turn.receipt.turn_id, "requests": requests, "decisions": decisions, "results": results}


@pytest.mark.parametrize("unscoped", [False, True], ids=["matched-clean", "null-turn-incomplete"])
def test_unscoped_unfinished_request_reaches_actual_closure(tmp_path, unscoped):
    path = tmp_path / "closure.sqlite"
    with _recording(path) as recorder:
        for name in ("first", "second"):
            with recorder.turn(name):
                request = _observe(recorder, "model.request", {"messages": []}, messages=[])
                _observe(recorder, "model.response", {}, model_call_id=request.model_call_id)
        if unscoped:
            _observe(recorder, "model.request", {"messages": []}, messages=[])
    assert _read(path, "SELECT close_state FROM runs")[0][0] == ("incomplete" if unscoped else "clean")
    assert [row[0] for row in _read(path, "SELECT capture_state FROM turns")] == ["partial" if unscoped else "complete"] * 2


@pytest.mark.parametrize("route", ["request", "dispatch", "result", "attribution"])
def test_committed_reference_paths_share_one_reader_and_close_before_admit(tmp_path, monkeypatch, route):
    with _recording(tmp_path / "scope.sqlite") as recorder:
        _, decision, dispatch, end = _seed(recorder)
        assert recorder._limits["committed_cache_items"] == 512
        with recorder._condition:
            recorder._committed.clear()
        with _track_readers(monkeypatch) as opened:
            original_admit = recorder._admit
            def admit(*args, **kwargs):
                assert all(item.closed and item.creator == item.closer == threading.get_ident() for item in opened)
                return original_admit(*args, **kwargs)
            with monkeypatch.context() as patch:
                patch.setattr(recorder, "_admit", admit)
                if route == "request":
                    message = {"content": "answer"}
                    binding = {"bindings": [{"decision_event_id": decision.event_id, "pointer": "/content",
                                             "result_event_id": end.event_id, "text_paths": [""]}]}
                    receipt = _observe(recorder, "model.request", {"messages": [message] * 4}, messages=[binding] * 4)
                elif route == "dispatch":
                    with recorder.dispatch(action="execute", name="echo", arguments={}, decision_event_ids=[decision.event_id] * 3) as scope:
                        receipt = _accepted(scope.receipt)
                elif route == "result":
                    receipt = _observe(recorder, "host.tool_result", "prepared", sources=[{"event_id": end.event_id}, {"event_id": decision.event_id}])
                else:
                    receipt = _accepted(recorder.start_operation(scope=recorder.capture_scope(), client_id="client", method="tools/call",
                        arguments={}, dispatch_event_id=dispatch.event_id, link_basis="host_hook"))
                    _accepted(recorder.finish_operation(receipt.ticket, status="ok", result="answer"))
            assert len(opened) == 1
            assert all(item.closed and item.creator == item.closer for item in opened)
            assert not receipt.losses


@pytest.mark.parametrize("failure", ["validation", "read", "capacity", "close"])
def test_identity_scope_failure_releases_reader_without_late_publication(tmp_path, monkeypatch, failure):
    path = tmp_path / "cleanup.sqlite"
    with _recording(path, ordinary_items=1, batch_items=1) as recorder:
        _, decision, _, _ = _seed(recorder)
        with recorder._condition:
            recorder._committed.clear()
        entered, release = threading.Event(), threading.Event()
        original_persist, original_admit = recorder._persist_bundle, recorder._admit
        admitted = []
        def held(connection, bundle):
            if bundle.kind == "cache.served":
                entered.set()
                assert release.wait(5)
            return original_persist(connection, bundle)
        def read_action(connection, arguments):
            if failure == "read":
                raise sqlite3.OperationalError("forced read failure")
        with monkeypatch.context() as patch:
            if failure == "capacity":
                patch.setattr(recorder, "_persist_bundle", held)
                _observe(recorder, "cache.served", {}, owner="host")
                assert entered.wait(5)
            before = len(_read(path, "SELECT event_id FROM events"))
            try:
                with _track_readers(monkeypatch, read_action, failure == "close") as opened:
                    def admit(*args, **kwargs):
                        assert all(item.closed and item.creator == item.closer for item in opened)
                        admitted.append(True)
                        return original_admit(*args, **kwargs)
                    patch.setattr(recorder, "_admit", admit)
                    sources = [{"event_id": decision.event_id}]
                    if failure == "validation":
                        sources += [{"event_id": decision.event_id, "pointer": "not-a-pointer"}]
                    receipt = recorder.observe("host.tool_result", scope=recorder.capture_scope(), payload="answer", facts={"sources": sources})
                    assert receipt.status == "rejected"
                    assert receipt.reason == {"validation": "invalid_input", "capacity": "capacity", "close": "writer_failed", "read": "writer_failed"}[failure]
                    assert len(opened) == 1 and opened[0].closed
                    assert opened[0].creator == opened[0].closer == threading.get_ident()
                    with pytest.raises(sqlite3.ProgrammingError):
                        opened[0].native.execute("SELECT 1")
                    assert bool(admitted) == (failure == "capacity")
                    if failure == "close":
                        assert opened[0].close_calls == 2
            finally:
                release.set()
        _drain(recorder)
        assert len(_read(path, "SELECT event_id FROM events")) == before + int(failure == "capacity")


def test_incomplete_current_request_precedes_invalid_comparison_token(tmp_path):
    path = tmp_path / "precedence.sqlite"
    ids = _history(path, 4)
    with closing(sqlite3.connect(path)) as connection:
        raw = connection.execute("SELECT details_json FROM events WHERE event_id=?", (ids["requests"][-1],)).fetchone()[0]
        connection.execute("UPDATE events SET details_json=? WHERE event_id=?", (json.dumps({**json.loads(raw), "complete": False}), ids["requests"][-1]))
        for identity, raw in connection.execute("SELECT link_id,details_json FROM links WHERE relation='answers'").fetchall():
            connection.execute("UPDATE links SET details_json=? WHERE link_id=?", (json.dumps({**json.loads(raw), "submitted_text_digest": {"scope": "wrong"}}), identity))
        connection.commit()
    with _context(path, ids["run"]) as ctx:
        rows = list(relations.answer_rows(ctx, ids["run"]))
        earlier = [row for row in rows if row["request_event_id"] != ids["requests"][-1]]
        later = [row for row in rows if row["request_event_id"] == ids["requests"][-1]]
        assert earlier and all(row["comparison_reason"] == "digest_scope_mismatch" for row in earlier)
        assert len(later) == 3 and all(row["comparison_reason"] == "observation_incomplete" for row in later)


@pytest.mark.parametrize("hint_scope", ["same", "other-request", "other-run"])
def test_witness_info_reuse_requires_exact_current_scope(tmp_path, monkeypatch, hint_scope):
    path = tmp_path / "current-request-scope.sqlite"
    ids = _history(path, 3)
    with _context(path, ids["run"]) as ctx:
        link = ctx.connection.execute("SELECT * FROM links WHERE relation='answers' AND witness_event_id=?", (ids["requests"][-1],)).fetchone()
        witness = relations.event_row(ctx, ids["run"], link["witness_event_id"], observed=True)
        identity = relations._binding_identity(json.loads(link["details_json"]))
        info = relations.request_info(ctx, ids["run"], witness["event_id"])
        expected = relations._message_binding_state(ctx, ids["run"], link, witness, identity)
        assert expected == ("pass", None)
        if hint_scope != "same":
            info = {"event": {"run_id": "other-run" if hint_scope == "other-run" else ids["run"],
                              "event_id": ids["requests"][0] if hint_scope == "other-request" else witness["event_id"]},
                    "status": "fail", "reason": "must_not_use_foreign_info"}
        calls = []
        original = relations.request_info
        def request_info(context, run_id, request_id):
            calls.append((run_id, request_id))
            return original(context, run_id, request_id)
        monkeypatch.setattr(relations, "request_info", request_info)
        assert relations._message_binding_state(ctx, ids["run"], link, witness, identity, witness_info=info) == expected
        assert calls == ([] if hint_scope == "same" else [(ids["run"], witness["event_id"])])
        assert all(value is not info for value in vars(ctx).values())
        assert all(value is not info for value, _cost in ctx._cache.entries.values())


@pytest.mark.parametrize("earlier", ["complete", "incomplete", "malformed", "missing-reference", "omitted"])
def test_prefix_minimum_never_replaces_earlier_membership_authority(tmp_path, monkeypatch, earlier):
    path = tmp_path / "authority.sqlite"
    ids = _history(path, 3)
    with closing(sqlite3.connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        link = connection.execute("SELECT * FROM links WHERE relation='answers' ORDER BY witness_event_id").fetchall()
        link = next(row for row in link if row["witness_event_id"] == ids["requests"][1])
        handle = json.loads(link["details_json"])["message_artifact_id"]
        event = connection.execute("SELECT * FROM events WHERE event_id=?", (ids["requests"][0],)).fetchone()
        manifest = json.loads(connection.execute("SELECT body_text FROM artifacts WHERE artifact_id=?", (event["payload_ref"],)).fetchone()[0])
        manifest["message_refs"].append(handle)
        if earlier == "malformed":
            manifest["field_refs"] = "not-an-array"
        if earlier == "missing-reference":
            manifest["message_refs"].append("missing-part")
        _write_artifact(connection, event["payload_ref"], manifest)
        if earlier == "incomplete":
            connection.execute("UPDATE events SET details_json=? WHERE event_id=?", (json.dumps({**json.loads(event["details_json"]), "complete": False}), event["event_id"]))
        if earlier == "omitted":
            connection.execute("UPDATE artifacts SET body_text=NULL,stored_sha256=NULL,stored_bytes=0,omitted_reason='test' WHERE artifact_id=?", (event["payload_ref"],))
        connection.commit()
    authority_reads = []
    original = relations.request_info
    def request_info(ctx, run_id, request_id):
        authority_reads.append(request_id)
        return original(ctx, run_id, request_id)
    with monkeypatch.context() as patch:
        patch.setattr(relations, "request_info", request_info)
        with _context(path, ids["run"]) as ctx:
            status = relations.relation_state(ctx, ids["run"], link)
            assert status == (("fail", "contradictory_first_witness_order") if earlier == "complete" else ("pass", None))
    if earlier != "omitted":
        assert ids["requests"][0] in authority_reads
    expected = reader.check(path, ids["run"], max_output_bytes=1_048_576)
    with monkeypatch.context() as patch:
        patch.setattr(common, "_CACHE_MAX_ENTRIES", 0)
        assert reader.check(path, ids["run"], max_output_bytes=1_048_576) == expected


def test_two_relative_bindings_and_repeated_handle_keep_order_and_pointers(tmp_path, monkeypatch):
    path = tmp_path / "relative.sqlite"
    with _recording(path) as recorder:
        with recorder.turn("relative pointers") as turn:
            _, decision, _, end = _seed(recorder)
            message = {"content": "answer", "nested": {"text": "answer"}}
            bindings = [{"decision_event_id": decision.event_id, "result_event_id": end.event_id,
                         "pointer": pointer, "text_paths": [""]} for pointer in ("/content", "/nested/text")]
            first = _observe(recorder, "model.request", {"messages": [message, message]}, messages=[{"bindings": bindings}] * 2)
            _observe(recorder, "model.response", {}, model_call_id=first.model_call_id)
            second = _observe(recorder, "model.request", {"messages": [message]}, messages=[{"bindings": bindings}])
            _observe(recorder, "model.response", {}, model_call_id=second.model_call_id)
            run_id = recorder.capture_scope().run_id
    with _context(path, run_id) as ctx:
        answers = list(relations.answer_rows(ctx, run_id))
        assert [row["target_pointer"] for row in answers] == ["/messages/0/content", "/messages/0/nested/text", "/messages/1/content", "/messages/1/nested/text", "/messages/0/content", "/messages/0/nested/text"]
        assert {row["binding_witness_event_id"] for row in answers} == {first.event_id}
        assert len({row["link_id"] for row in answers}) == 2
        assert all(row["text_equal"] is True and row["result_event_id"] == end.event_id for row in answers)
    expected = reader.explain(path, run_id, turn.receipt.turn_id, max_output_bytes=1_048_576)
    graph = reader.slice(path, run_id, second.event_id, max_output_bytes=1_048_576)
    with monkeypatch.context() as patch:
        patch.setattr(common, "_CACHE_MAX_ENTRIES", 1)
        assert reader.explain(path, run_id, turn.receipt.turn_id, max_output_bytes=1_048_576) == expected
        assert reader.slice(path, run_id, second.event_id, max_output_bytes=1_048_576) == graph


@pytest.mark.parametrize("missing", [False, True], ids=["present", "cached-none"])
def test_warm_cache_deadline_returns_no_partial_data_and_next_call_is_fresh(tmp_path, monkeypatch, missing):
    path = tmp_path / "deadline.sqlite"
    ids = _history(path, 2)
    clock = [100.0]
    contexts = []
    with monkeypatch.context() as patch:
        patch.setattr(common, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        def work(ctx):
            contexts.append(ctx)
            identity = "missing" if missing else ids["requests"][0]
            assert (relations.event_row(ctx, ids["run"], identity) is None) == missing
            assert ctx._cache.entries
            clock[0] = 111.0
            relations.event_row(ctx, ids["run"], identity)
            raise AssertionError("deadline must precede a warm cache hit")
        result = common.run_read("check", path, {"run_id": ids["run"]}, work, max_output_bytes=65536, no_content=False)
        assert not result["ok"] and result["data"] is None and result["error"]["code"] == "query_timeout"
        assert contexts[0]._cache.entries == {} and contexts[0]._cache.bytes == 0
        with pytest.raises(sqlite3.ProgrammingError):
            contexts[0].connection.execute("SELECT 1")
        clock[0] = 100.0
        assert reader.check(path, ids["run"])["ok"]


def test_live_read_retains_snapshot_and_later_public_call_sees_commit(tmp_path):
    path = tmp_path / "live.sqlite"
    with _recording(path) as recorder:
        _observe(recorder, "cache.served", {}, owner="host")
        _drain(recorder)
        read_started, resume = threading.Event(), threading.Event()
        output = {}
        def work(ctx):
            count = ctx.connection.execute("SELECT count(*) FROM events").fetchone()[0]
            read_started.set()
            assert resume.wait(5)
            return {"before": count, "after": ctx.connection.execute("SELECT count(*) FROM events").fetchone()[0]}
        def inspect_live():
            output["result"] = common.run_read("check", path, {"run_id": recorder.capture_scope().run_id}, work,
                                               max_output_bytes=65536, no_content=False)
        thread = threading.Thread(target=inspect_live)
        thread.start()
        try:
            assert read_started.wait(5)
            _observe(recorder, "cache.served", {}, owner="host")
            _drain(recorder)
            resume.set()
            thread.join(5)
            assert not thread.is_alive()
        finally:
            resume.set()
            thread.join(5)
        assert output["result"]["ok"] and output["result"]["data"] == {"before": 1, "after": 1}
        fresh = reader.query(path, "SELECT count(*) FROM events")
        assert fresh["ok"] and fresh["data"]["rows"] == [[2]]


def _call_route(route, path, ids, **options):
    if route == "check":
        return reader.check(path, ids["run"], **options)
    if route == "turns":
        return reader.find_turns(path, ids["run"], **options)
    if route == "explain":
        return reader.explain(path, ids["run"], ids["turn"], **options)
    if route == "payload":
        return reader.payload(path, ids["run"], ids["artifact"], **options)
    return reader.slice(path, ids["run"], ids["requests"][-1], **options)


def _route_args(route, path, ids):
    base = [route, str(path)]
    if route == "explain":
        base += ["--turn", ids["turn"]]
    elif route == "payload":
        base.append(ids["artifact"])
    elif route == "slice":
        base.append(ids["requests"][-1])
    return base


@pytest.mark.parametrize("route", [
    "check",
    "turns",
])
def test_scoped_timeout_invalid_before_open_for_api_and_installed_dispatch(tmp_path, monkeypatch, capsys, route):
    missing = tmp_path / "missing.sqlite"
    ids = {"run": "r", "turn": "t", "artifact": "a", "requests": ["e"]}
    def forbidden(*args, **kwargs):
        raise AssertionError("invalid timeout must not open a recording or infer its run")
    monkeypatch.setattr(common, "open_read", forbidden)
    for value in (True, False, 0, -1, 31, float("nan"), float("inf"), -float("inf")):
        result = _call_route(route, missing, ids, timeout=value)
        assert not result["ok"] and result["error"]["reason"] == "invalid_timeout"
        monkeypatch.setattr(sys, "argv", ["evidattice", *_route_args(route, missing, ids), "--timeout=" + str(value)])
        assert cli.main() == 1
        output = capsys.readouterr()
        assert not output.err
        refusal = json.loads(output.out)
        assert not refusal["ok"] and refusal["error"]["reason"] in ("invalid_timeout", "invalid_cli")
    assert not missing.exists()


def test_timeout_discovery_matches_public_operation_defaults():
    data = reader.schema()["data"]
    for name in ("runs", "check", "find_turns", "explain", "payload", "slice"):
        assert data["operations"][name]["optional_defaults"]["timeout"] == 10.0
        parameter = signatures.signature(getattr(reader, name)).parameters["timeout"]
        assert parameter.default == 10.0 and parameter.kind == signatures.Parameter.KEYWORD_ONLY
    assert data["limits"]["scoped_reader_timeout"] == {"default": 10.0, "min_exclusive": 0, "max": 30}
    assert data["limits"]["query_snapshot_timeout"] == {"default": 10.0, "min_exclusive": 0, "max": 30}
    assert data["limits"]["db_deadline_seconds"] == 10
    assert data["operations"]["query"]["optional_defaults"]["timeout"] == 10.0
    assert data["operations"]["snapshot"]["optional_defaults"] == {"timeout": 10.0}


@pytest.mark.parametrize("failure", ["deadline", "storage"])
def test_interrupted_prefix_never_publishes_partial_coverage(tmp_path, monkeypatch, failure):
    path = tmp_path / "prefix-failure.sqlite"
    ids = _history(path, 5)
    clock, observed = [100.0], {}
    with monkeypatch.context() as patch:
        patch.setattr(common, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        def work(ctx):
            observed["context"] = ctx
            witness = relations.event_row(ctx, ids["run"], ids["requests"][-1], observed=True)
            store = ctx._cache.store
            def interrupt(key, value):
                store(key, value)
                if key[0] == "member_min" and not observed.get("interrupted"):
                    observed["interrupted"] = True
                    if failure == "deadline":
                        clock[0] = 111.0
                    else:
                        ctx.connection.interrupt()
            ctx._cache.store = interrupt
            try:
                relations._earlier_binding_member(ctx, ids["run"], witness, "not-present")
            except (common.InspectionError, sqlite3.Error):
                observed["watermarks"] = dict(ctx._member_through)
                raise
            raise AssertionError("an interrupted prefix cannot prove absence")
        result = common.run_read("check", path, {"run_id": ids["run"]}, work, max_output_bytes=65536, no_content=False)
    assert observed["interrupted"] and observed["watermarks"] == {}
    assert not result["ok"] and result["data"] is None
    assert result["error"]["code"] == ("query_timeout" if failure == "deadline" else "recording_unreadable")
    ctx = observed["context"]
    assert not ctx._cache.entries and not ctx._member_through
    with pytest.raises(sqlite3.ProgrammingError):
        ctx.connection.execute("SELECT 1")
    assert reader.check(path, ids["run"])["ok"]


# Pre-repair relation is an explicit semantic oracle, not derived from candidate SQL.
_R9_ORIGINAL_MEMBERS_SQL = "\nSELECT e.run_id,e.event_id AS request_event_id,e.turn_id,e.model_call_id,\n       e.sequence AS request_sequence,e.payload_ref AS manifest_ref,\n       CAST(m.key AS INTEGER) AS message_index,\n       json_extract(CASE WHEN json_valid(a.body_text) THEN a.body_text ELSE '{}' END,'$.message_path') AS message_path,\n       json_extract(CASE WHEN json_valid(a.body_text) THEN a.body_text ELSE '{}' END,'$.message_path') || '/' || m.key AS message_pointer,\n       m.value AS message_artifact_id,p.artifact_id IS NULL AS artifact_missing,\n       p.omitted_reason,p.redacted,p.truncated\nFROM observed_events e\nJOIN artifacts a ON a.run_id=e.run_id AND a.artifact_id=e.payload_ref\nJOIN json_each(CASE WHEN json_valid(a.body_text) THEN a.body_text ELSE '{}' END,'$.message_refs') m\nLEFT JOIN artifacts p ON p.run_id=e.run_id AND p.artifact_id=m.value\nWHERE e.kind='model.request' AND a.representation='request_refs/2'\n  AND json_extract(CASE WHEN json_valid(a.body_text) THEN a.body_text ELSE '{}' END,'$.format')='request_refs/2'\n  AND m.type='text'\n"


def _r9_occurrence_snapshot(path, run_id, **selection):
    """Capture full typed rows, ordering, multiplicity and emitted diagnostics."""
    with _context(path, run_id) as ctx:
        rows = []
        for row, state, result_id, equal, reason in relations._answer_states(
                ctx, run_id, **selection):
            typed = tuple((type(value).__name__, value) for value in tuple(row))
            rows.append((tuple(row.keys()), typed, state, result_id, equal, reason))
        return rows, (ctx.unknowns, ctx.cutoffs, ctx.diagnostics_omitted)


def _r9_compare_original_members(path, run_id, monkeypatch, **selection):
    with monkeypatch.context() as patch:
        patch.setattr(relations, "MEMBERS_SQL", _R9_ORIGINAL_MEMBERS_SQL)
        expected = _r9_occurrence_snapshot(path, run_id, **selection)
    actual = _r9_occurrence_snapshot(path, run_id, **selection)
    assert actual == expected
    return actual


@pytest.mark.parametrize("message_path", [
    None, True, 7, 0.30000000000000004, {"nested": 1}, ["messages"], "/messages",
], ids=["null", "boolean", "integer", "precise-real", "object", "array", "text"])
def test_member_path_guard_preserves_scalar_types(tmp_path, monkeypatch, message_path):
    path = tmp_path / "guard-path-type.sqlite"
    ids = _history(path, 4)
    with closing(sqlite3.connect(path)) as connection:
        manifests = connection.execute(
            "SELECT artifact_id,body_text FROM artifacts WHERE representation='request_refs/2'"
        ).fetchall()
        for artifact_id, body in manifests:
            value = json.loads(body)
            value["message_path"] = message_path
            _write_artifact(connection, artifact_id, value)
        connection.commit()
    before = path.read_bytes()
    rows, _diagnostics = _r9_compare_original_members(path, ids["run"], monkeypatch)
    assert len(rows) == 6, "Malformed path values must retain occurrence multiplicity"
    assert path.read_bytes() == before


def test_answer_decision_selectors_preserve_complete_ordered_occurrences(tmp_path):
    """Select complete typed occurrences without consuming an iterator twice."""
    path = tmp_path / "decision-selectors.sqlite"
    ids = _history(path, 4)
    first_decision = ids["decisions"][0]
    selectors = ([first_decision], (value for value in [first_decision]),
                 [first_decision, first_decision])
    snapshots = [_r9_occurrence_snapshot(path, ids["run"], decision_ids=selector)
                 for selector in selectors]
    expected = [(ids["run"], request, first_decision, ids["results"][0],
                 "/messages/2/content") for request in ids["requests"][1:]]
    for snapshot in snapshots:
        facts = []
        for names, typed, _state, result_id, _equal, _reason in snapshot[0]:
            row = dict(zip(names, (value for _kind, value in typed)))
            facts.append((row["run_id"], row["request_event_id"],
                          row["source_event_id"], result_id, row["target_pointer"]))
        assert facts == expected, "The first decision occurs exactly once in each later request, in order"
        assert snapshot == snapshots[0], "List, generator and repeated IDs preserve every typed row and diagnostic"

    all_snapshot = _r9_occurrence_snapshot(path, ids["run"], decision_ids=None)
    all_facts = []
    for names, typed, _state, result_id, _equal, _reason in all_snapshot[0]:
        row = dict(zip(names, (value for _kind, value in typed)))
        all_facts.append((row["request_event_id"], row["source_event_id"],
                          result_id, row["target_pointer"]))
    all_expected = [(ids["requests"][request_index], ids["decisions"][decision_index],
                     ids["results"][decision_index], f"/messages/{2 * decision_index + 2}/content")
                    for request_index in range(1, 4) for decision_index in range(request_index)]
    assert all_facts == all_expected, "None retains all six independently known history occurrences"
    snapshots.append(all_snapshot)

    for selector in ([], (value for value in []), ["nonexistent-decision"]):
        empty = _r9_occurrence_snapshot(path, ids["run"], decision_ids=selector)
        assert empty[0] == [], "Empty and nonexistent decisions cannot manufacture occurrences"
        snapshots.append(empty)
    limited = _r9_occurrence_snapshot(path, ids["run"], request_ids=ids["requests"][-2:],
                                      decision_ids=[first_decision], limit=1)
    assert limited[0] == [snapshots[0][0][1]], "Combined request selection and LIMIT retain requests[-2] with all row fields"
    snapshots.append(limited)

    for rows, diagnostics in snapshots:
        assert diagnostics == ([], [], {"unknowns": 0, "cutoffs": 0}), "Healthy selected history has no diagnostics or omitted notices"
        assert all(type(value) is int for value in diagnostics[2].values()), "Diagnostic counters retain integer scalar types"
        for _names, _typed, state, result_id, equal, reason in rows:
            assert type(state) is str and state == "linked", "Every selected occurrence retains its linked state and type"
            assert type(result_id) is str and result_id in ids["results"], "Every result retains a recorded string identity"
            assert equal is True and reason is None, "Healthy comparisons remain boolean true with no reason"
