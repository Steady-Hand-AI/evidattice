"""Focused tests for BehaviorRecorder on canonical 7-table schema 6."""
import asyncio
from contextlib import closing
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3

import pytest

from evidattice import Recorder, inspect
from evidattice.behavior import BehaviorRecorder


_HOST_COVERAGE = {"producers": {"model": None, "host": "test.host", "mcp": None}}
_SIDECARS = ("-wal", "-shm", "-journal")


def _open_ro(path):
    return closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro&immutable=1", uri=True))


def _no_sidecars(path):
    return all(not Path(str(path) + suffix).exists() for suffix in _SIDECARS)


def test_behavior_recorder_writes_portable_schema_v6_with_zero_mcp_operations(tmp_path):
    path = tmp_path / "behavior.sqlite"
    with BehaviorRecorder(path, environment={"suite": "unit"}) as recorder:
        run_id = recorder.run_id
        assert recorder.path == path.resolve()
        assert recorder.health().state == "accepting"
        with recorder.scenario("checkout", version="2", conditions={"variant": "a"}, repeat_index=1) as scenario:
            assert scenario.turn_id is not None
            with scenario.operation("subtotal", payload={"items": 2}):
                total = Decimal("4.25") + Decimal("5.75")
            scenario.measure("subtotal", total, unit="USD")
            scenario.measure("zero", Decimal("-0.0"))
            scenario.measure("scale", Decimal("1E+3"))
            scenario.measure("tax", value_type="decimal", state="missing", reason="not calculated")
            scenario.check("subtotal_positive", state="pass", reason="above zero", payload={"ok": True})

    assert _no_sidecars(path)
    with _open_ro(path) as db:
        assert db.execute("PRAGMA application_id").fetchone() == (0,)
        assert db.execute("PRAGMA user_version").fetchone() == (6,)
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT count(*) FROM operations").fetchone() == (0,)
        run_row = db.execute("SELECT run_id, close_state, coverage_json FROM runs").fetchone()
        assert run_row[:2] == (run_id, "clean")
        assert json.loads(run_row[2])["producers"] == {"model": None, "host": "evidattice.behavior", "mcp": None}

        turn = db.execute(
            "SELECT dataset_item_id, repeat_index, conditions_json, host_outcome, capture_state FROM turns"
        ).fetchone()
        assert turn[:2] == ("checkout", 1)
        assert json.loads(turn[2]) == {"version": "2", "variant": "a"}
        assert turn[3:] == ("returned", "complete")

        events = db.execute(
            "SELECT e.kind, e.name, e.state, e.details_json, a.body_text "
            "FROM events e LEFT JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_id=e.payload_ref "
            "ORDER BY e.sequence"
        ).fetchall()
        assert [(row[0], row[1], row[2]) for row in events] == [
            ("host.operation", "subtotal", "ok"),
            ("host.measurement", "subtotal", "present"),
            ("host.measurement", "zero", "present"),
            ("host.measurement", "scale", "present"),
            ("host.measurement", "tax", "missing"),
            ("host.check", "subtotal_positive", "pass"),
        ]
        assert json.loads(events[0][3])["duration_ms"] >= 0.0
        assert json.loads(events[0][4]) == {"items": 2}
        assert json.loads(events[1][3])["value_type"] == "decimal"
        assert json.loads(events[1][3])["unit"] == "USD"
        assert json.loads(events[1][4]) == "10"
        assert json.loads(events[2][4]) == "0"
        assert json.loads(events[3][4]) == "1000"
        assert events[4][4] is None and json.loads(events[4][3])["reason"] == "not calculated"
        assert json.loads(events[5][3])["reason"] == "above zero" and json.loads(events[5][4]) == {"ok": True}

    runs = inspect.runs(path)
    assert runs["ok"] and len(runs["data"]["items"]) == 1
    turns = inspect.find_turns(path)
    assert turns["ok"] and turns["data"]["items"][0]["turn"]["dataset_item_id"] == "checkout"
    explained = inspect.explain(path)
    assert explained["ok"] and explained["data"]["counts"]["events"] == 6
    queried = inspect.query(path, "SELECT count(*) AS n FROM events WHERE kind='host.measurement'")
    assert queried["ok"] and queried["data"]["rows"] == [[4]]


def test_observe_call_and_operation_preserve_exact_identity_and_never_crash_on_capture_failure(tmp_path, monkeypatch):
    path = tmp_path / "calls.sqlite"
    sentinel = object()
    custom_error = type("LongError" * 40, (RuntimeError,), {})("exact-failure")
    timeout_error = TimeoutError("exact-timeout")
    cancelled_error = asyncio.CancelledError()

    def fn(*, name, fn):
        return (sentinel, name, fn)

    with BehaviorRecorder(path) as recorder:
        with recorder.scenario("ok-calls") as scenario:
            returned = scenario.observe_call("kwarg-safe", fn, name="alice", fn="bob")
            assert returned[0] is sentinel and returned[1:] == ("alice", "bob")
            with pytest.raises(TimeoutError) as caught_timeout:
                scenario.observe_call("timed", lambda: (_ for _ in ()).throw(timeout_error))
            assert caught_timeout.value is timeout_error
            with pytest.raises(RuntimeError) as caught_custom:
                scenario.observe_call("boom", lambda: (_ for _ in ()).throw(custom_error))
            assert caught_custom.value is custom_error
            # Capture failure inside observe must never crash user code.
            monkeypatch.setattr(recorder._recorder, "observe", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk")))
            assert scenario.observe_call("survives", lambda: sentinel) is sentinel
            with pytest.raises(RuntimeError) as caught_after_loss:
                scenario.observe_call("survives-error", lambda: (_ for _ in ()).throw(custom_error))
            assert caught_after_loss.value is custom_error

        monkeypatch.undo()
        with pytest.raises(asyncio.CancelledError) as caught_cancel:
            with recorder.scenario("cancelled-scenario") as scenario:
                with scenario.operation("cancelled-op"):
                    raise cancelled_error
        assert caught_cancel.value is cancelled_error
        with pytest.raises(RuntimeError) as caught_scenario_err:
            with recorder.scenario("failed-scenario"):
                raise custom_error
        assert caught_scenario_err.value is custom_error

    with _open_ro(path) as db:
        outcomes = dict(db.execute("SELECT dataset_item_id, host_outcome FROM turns").fetchall())
        assert outcomes == {"ok-calls": "returned", "cancelled-scenario": "cancelled", "failed-scenario": "error"}
        ops = db.execute("SELECT name, state, details_json FROM events WHERE kind='host.operation' ORDER BY sequence").fetchall()
        assert [(name, state) for name, state, _ in ops] == [
            ("kwarg-safe", "ok"), ("timed", "timeout"), ("boom", "error"), ("cancelled-op", "cancelled"),
        ]
        assert json.loads(ops[1][2])["error_type"] == "TimeoutError"
        assert len(json.loads(ops[2][2])["error_type"].encode("utf-8")) <= 256
        assert db.execute("SELECT count(*) FROM operations").fetchone() == (0,)


def test_validation_lifecycle_and_process_guards(tmp_path, monkeypatch):
    path = tmp_path / "guards.sqlite"
    recorder = BehaviorRecorder(path)
    with pytest.raises(ValueError):
        with recorder.scenario(""):
            pass
    with pytest.raises(TypeError):
        with recorder.scenario("bad-conditions", conditions=["not-a-mapping"]):  # type: ignore[arg-type]
            pass
    with recorder.scenario("active") as scenario:
        for bad in (Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")):
            with pytest.raises(ValueError):
                scenario.measure("bad-dec", bad)
        with pytest.raises(RuntimeError):
            recorder.close()
    with pytest.raises(RuntimeError):
        scenario.measure("after-exit", 1)
    with pytest.raises(RuntimeError):
        with scenario.operation("after-exit"):
            pass

    child_pid = os.getpid() + 999
    monkeypatch.setattr(os, "getpid", lambda: child_pid)
    with pytest.raises(RuntimeError):
        recorder.health()
    with pytest.raises(RuntimeError):
        recorder.close()
    monkeypatch.undo()

    closed = recorder.close()
    assert closed.writer_stopped and closed.portable and closed.run_close_state == "clean"
    with pytest.raises(RuntimeError):
        with recorder.scenario("after-close"):
            pass


@pytest.mark.parametrize("order", ["recorder_first", "behavior_first"])
def test_bidirectional_append_with_core_recorder_and_directory_path(tmp_path, order):
    target_dir = tmp_path / "shared"
    directory_arg = str(target_dir) + os.sep
    expected_file = target_dir / "evidattice.sqlite"

    def run_core():
        target_dir.mkdir(exist_ok=True)
        rec = Recorder(expected_file, capture="content", coverage=_HOST_COVERAGE, mode="append")
        try:
            with rec.turn("core-turn"):
                assert rec.observe("host.operation", scope=rec.capture_scope(),
                                   facts={"name": "core-op", "state": "ok"}).status == "accepted"
        finally:
            assert rec.close().portable

    def run_behavior():
        with BehaviorRecorder(directory_arg) as rec:
            assert rec.path == expected_file.resolve()
            with rec.scenario("behavior-turn") as scenario:
                scenario.measure("latency", Decimal("1.50"), unit="ms")
                scenario.check("healthy", state="pass")

    steps = (run_core, run_behavior) if order == "recorder_first" else (run_behavior, run_core)
    for step in steps:
        step()

    assert list(target_dir.iterdir()) == [expected_file]
    assert _no_sidecars(expected_file)
    with _open_ro(expected_file) as db:
        assert db.execute("PRAGMA application_id").fetchone() == (0,)
        assert db.execute("PRAGMA user_version").fetchone() == (6,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT close_state FROM runs").fetchall() == [("clean",), ("clean",)]
        assert db.execute("SELECT count(*) FROM operations").fetchone() == (0,)
    runs = inspect.runs(expected_file)
    assert runs["ok"] and len(runs["data"]["items"]) == 2
    assert inspect.find_turns(expected_file)["ok"]


def test_retired_schema7_file_is_refused_untouched_by_writer_and_readers(tmp_path):
    retired = tmp_path / "retired-schema7.sqlite"
    with closing(sqlite3.connect(retired)) as db:
        db.execute("PRAGMA application_id = 0x46524248")
        db.execute("PRAGMA user_version = 7")
        db.execute("CREATE TABLE runs(run_id TEXT PRIMARY KEY)")
        db.commit()
    before = retired.read_bytes()

    with pytest.raises(FileExistsError):
        BehaviorRecorder(retired)
    result = inspect.runs(retired)
    assert result["ok"] is False and result["data"] is None
    assert (result["error"]["code"], result["error"]["reason"]) == ("incompatible_schema", "schema_application_id")
    assert retired.read_bytes() == before
    assert _no_sidecars(retired)


@pytest.mark.parametrize("kwargs", [
    {"capture": "bad"},
    {"mode": "bad"},
    {"environment": object()},
    {"environment": {"bad": "\ud800"}},
], ids=["bad-capture", "bad-mode", "nonjson-env", "surrogate-env"])
def test_invalid_constructor_options_leave_trailing_slash_directory_uncreated(tmp_path, kwargs):
    missing_dir = tmp_path / "should_not_exist"
    with pytest.raises(ValueError):
        BehaviorRecorder(str(missing_dir) + os.sep, **kwargs)
    assert not missing_dir.exists()

    valid_dir = tmp_path / "valid_dir"
    with BehaviorRecorder(str(valid_dir) + os.sep) as recorder:
        assert recorder.path == (valid_dir / "evidattice.sqlite").resolve()
    assert valid_dir.is_dir() and (valid_dir / "evidattice.sqlite").is_file() and _no_sidecars(valid_dir / "evidattice.sqlite")
