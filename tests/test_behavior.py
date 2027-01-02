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


def test_default_path_and_disabled_lifecycle(tmp_path, monkeypatch):
    from evidattice import MISSING, EvidenceReadError, assert_evidence

    monkeypatch.chdir(tmp_path)
    with BehaviorRecorder() as default_rec:
        assert default_rec.path == (tmp_path / "evidattice.sqlite").resolve()
        assert isinstance(default_rec.run_id, str) and default_rec.run_id
        with default_rec.scenario("default") as sc:
            sc.check("ok", "pass")
    assert (tmp_path / "evidattice.sqlite").is_file()
    assert assert_evidence()["scope"]["run_id"] == default_rec.run_id
    assert assert_evidence(default_rec)["scope"]["run_id"] == default_rec.run_id

    missing_dir = tmp_path / "never_created"
    for label, factory in (
        ("none", lambda: BehaviorRecorder(None)),
        ("enabled_false", lambda: BehaviorRecorder(str(missing_dir) + os.sep, enabled=False)),
    ):
        rec = factory()
        assert rec.path is None, label
        assert rec.run_id is None, label
        assert rec.health() is None, label
        assert rec.finalize() is None, label
        for bad_timeout in (0, -1.0, float("nan"), float("inf"), True, "5"):
            with pytest.raises(ValueError):
                rec.close(timeout=bad_timeout)  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                asyncio.run(rec.aclose(timeout=bad_timeout))  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                rec.finalize(timeout=bad_timeout)  # type: ignore[arg-type]

        with rec:
            with rec.scenario("disabled-sc") as sc:
                assert sc.turn_id is None
                with pytest.raises(ValueError):
                    sc.check("bad", state="failed")  # type: ignore[arg-type]
                with pytest.raises(ValueError):
                    sc.measure("bad", float("nan"))
                with pytest.raises(ValueError):
                    sc.measure("bad", Decimal("NaN"))
                with sc.operation("noop", payload=object()):
                    ran = True
                assert ran
                assert sc.observe_call("fn", lambda a, b: a + b, 3, 4) == 7
                m_res = sc.measure("m", 1)
                c_res = sc.check("c", "pass")
                assert (m_res.status, m_res.reason, m_res.turn_id) == ("rejected", "recorder_closed", None)
                assert (c_res.status, c_res.reason, c_res.turn_id) == ("rejected", "recorder_closed", None)
        assert rec.close() is None
        assert asyncio.run(rec.aclose()) is None
        assert rec.finalize() is None
        with pytest.raises(EvidenceReadError) as caught:
            assert_evidence(rec)
        assert caught.value.reason == "recording_disabled"
    assert not missing_dir.exists()

    # Invalid constructor options raise eagerly even when path=None or enabled=False.
    for kwargs in (
        {"enabled": "false"},
        {"enabled": 0},
        {"capture": "bad", "enabled": False},
        {"mode": "bad", "enabled": False},
        {"environment": object(), "enabled": False},
        {"environment": MISSING, "enabled": False},
    ):
        with pytest.raises(ValueError):
            BehaviorRecorder(str(missing_dir) + os.sep, **kwargs)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            BehaviorRecorder(None, **kwargs)  # type: ignore[arg-type]
    assert not missing_dir.exists()


def test_aclose_finalize_and_exit_exc_type_semantics(tmp_path, monkeypatch):
    path = tmp_path / "async_close.sqlite"
    rec = BehaviorRecorder(path)
    with rec.scenario("async-sc") as sc:
        sc.check("ok", "pass")
        with pytest.raises(RuntimeError):
            asyncio.run(rec.aclose())
    running = rec.finalize()
    assert running is not None and not running.writer_stopped and running.reason == "writer_running"
    for bad_timeout in (0, -1, float("nan"), True):
        with pytest.raises(ValueError):
            asyncio.run(rec.aclose(timeout=bad_timeout))
        with pytest.raises(ValueError):
            rec.finalize(timeout=bad_timeout)
    closed = asyncio.run(rec.aclose())
    assert closed is not None and closed.writer_stopped and closed.portable and closed.run_close_state == "clean"
    retried = rec.finalize()
    assert retried is not None and retried.writer_stopped and retried.portable and retried.run_close_state == "clean"
    assert _no_sidecars(path)

    # __exit__ checks exc_type is None (matching AgentRecorder.__exit__).
    path2 = tmp_path / "exit_sem.sqlite"
    rec2 = BehaviorRecorder(path2)
    monkeypatch.setattr(rec2, "close", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("close-failed")))
    # Non-None exc_type with exc=None suppresses close() error.
    rec2.__exit__(ValueError, None, None)
    # None exc_type propagates close() error.
    with pytest.raises(RuntimeError, match="close-failed"):
        rec2.__exit__(None, None, None)
    monkeypatch.undo()
    final = rec2.close()
    assert final is not None and final.portable


def test_eager_control_validation_rich_payloads_and_opaque_containment(tmp_path):
    from dataclasses import dataclass
    from datetime import date, datetime, time, timezone
    import enum
    from typing import NamedTuple
    import uuid

    class Status(enum.Enum):
        READY = "ready"

    class Pair(NamedTuple):
        left: str
        right: Decimal

    @dataclass
    class Metric:
        cost: Decimal
        path: Path

    class Dumpable:
        def model_dump(self, mode=None):
            return {"mode": mode, "items": (1, Decimal("2.50"))}

    rich_path = tmp_path / "rich.sqlite"
    uid = uuid.UUID("12345678-1234-5678-1234-567812345678")
    with BehaviorRecorder(rich_path) as rec:
        with rec.scenario("rich-sc") as sc:
            for bad in (
                lambda: sc.check("c", state="failed"),  # type: ignore[arg-type]
                lambda: sc.check("c", state="ok"),  # type: ignore[arg-type]
                lambda: sc.check("c", "pass", reason=5),  # type: ignore[arg-type]
                lambda: sc.measure("m", float("nan")),
                lambda: sc.measure("m", float("inf")),
                lambda: sc.measure("m", float("-inf")),
                lambda: sc.measure("m", Decimal("NaN")),
                lambda: sc.measure("m", 1, state="bad"),  # type: ignore[arg-type]
                lambda: sc.measure("m", 1, unit=5),  # type: ignore[arg-type]
                lambda: sc.measure("m", 1, value_type=5),  # type: ignore[arg-type]
                lambda: sc.measure("m", 1, reason=5),  # type: ignore[arg-type]
            ):
                with pytest.raises(ValueError):
                    bad()

            with sc.operation("rich-op", payload={
                "pair": Pair("k", Decimal("4.50")),
                "metric": Metric(Decimal("1.00"), Path("x/y")),
                "status": Status.READY,
                "uid": uid,
                "dt": datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
                "d": date(2026, 1, 2),
                "t": time(3, 4, 5),
                "tags": {"b", "a"},
                "dump": Dumpable(),
            }):
                pass
            assert sc.measure("tuple-val", (Decimal("3.25"), 2)).status == "accepted"
            assert sc.check("rich-check", "pass", payload=("ok", Decimal("9.00"))).status == "accepted"

    with _open_ro(rich_path) as db:
        assert db.execute("SELECT close_state, dropped_events FROM runs").fetchall() == [("clean", 0)]
        rows = db.execute(
            "SELECT e.kind, e.name, a.body_text FROM events e "
            "LEFT JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_id=e.payload_ref ORDER BY e.sequence"
        ).fetchall()
        assert [(r[0], r[1]) for r in rows] == [
            ("host.operation", "rich-op"),
            ("host.measurement", "tuple-val"),
            ("host.check", "rich-check"),
        ]
        op_body = json.loads(rows[0][2])
        assert op_body["pair"] == {"left": "k", "right": "4.5"}
        assert op_body["metric"] == {"cost": "1", "path": "x/y"}
        assert op_body["status"] == "ready"
        assert op_body["uid"] == "12345678-1234-5678-1234-567812345678"
        assert op_body["tags"] == ["a", "b"]
        assert op_body["dump"] == {"mode": "json", "items": [1, "2.5"]}
        assert json.loads(rows[1][2]) == ["3.25", 2]
        assert json.loads(rows[2][2]) == ["ok", "9"]

    # Opaque object() payloads never crash user code (containment inside self._observe).
    opaque_path = tmp_path / "opaque.sqlite"
    body_ran = False
    with BehaviorRecorder(opaque_path) as rec:
        with rec.scenario("opaque-sc") as sc:
            with sc.operation("unserializable", payload=object()):
                body_ran = True
            m_res = sc.measure("opaque-m", object())
            c_res = sc.check("opaque-c", "pass", payload=object())
            assert m_res.status == "rejected" and m_res.reason == "invalid_input"
            assert c_res.status == "rejected" and c_res.reason == "invalid_input"
    assert body_ran
    assert _no_sidecars(opaque_path)


def test_fast_loop_backpressure_explicit_limits_and_eager_validation(tmp_path):
    from types import MappingProxyType
    from evidattice import _config, assert_evidence

    # Core DEFAULT_LIMITS remain untouched.
    assert _config.DEFAULT_LIMITS["ordinary_items"] == 256
    assert _config.DEFAULT_LIMITS["batch_items"] == 64

    # 1. Default BehaviorRecorder tight 400-scenario loop records 100% cleanly via backpressure.
    fast_path = tmp_path / "fast_loop.sqlite"
    rec = BehaviorRecorder(fast_path)
    for idx in range(400):
        with rec.scenario(f"sc_{idx}") as sc:
            assert sc.measure("step", idx).status == "accepted"
            assert sc.check("ok", "pass", payload={"i": idx}).status == "accepted"
    closed = rec.close()
    assert closed is not None and closed.writer_stopped and closed.portable and closed.run_close_state == "clean"
    health = rec.health()
    assert health is not None
    assert health.dropped_events == 0
    assert health.reason_counts["capacity"] == 0
    assert health.reason_counts["body_omitted"] == 0
    assert health.reason_counts["turn_update_lost"] == 0
    assert _no_sidecars(fast_path)

    with _open_ro(fast_path) as db:
        close_state, dropped, writer_errors, policy_json = db.execute(
            "SELECT close_state, dropped_events, writer_errors, policy_json FROM runs"
        ).fetchone()
        policy = json.loads(policy_json)
        assert (close_state, dropped, writer_errors) == ("clean", 0, 0)
        assert policy["limits"]["ordinary_items"] == 4096
        assert policy["limits"]["batch_items"] == 256
        assert policy["health"]["reason_counts"]["capacity"] == 0
        assert db.execute(
            "SELECT count(*) FROM turns WHERE host_outcome='returned' AND capture_state='complete'"
        ).fetchone() == (400,)
        assert db.execute("SELECT count(*) FROM events").fetchone() == (800,)
        assert db.execute("SELECT count(*) FROM operations").fetchone() == (0,)

    gated = assert_evidence(rec)
    assert gated["scope"]["run_id"] == rec.run_id and gated["data"]["status"] == "pass"

    # 2. Explicit limits= remains strictly non-blocking (both ordinary_bytes=1 and ordinary_items=1).
    bytes_path = tmp_path / "explicit_bytes.sqlite"
    with BehaviorRecorder(bytes_path, limits={"ordinary_bytes": 1}) as limited_bytes:
        with limited_bytes.scenario("capped") as sc:
            sc.check("ok", "pass")
        lb_health = limited_bytes.health()
        assert lb_health is not None
        assert lb_health.ordinary.max_bytes == 1
        assert lb_health.reason_counts["capacity"] > 0

    items_path = tmp_path / "explicit_items.sqlite"
    with BehaviorRecorder(items_path, limits={"ordinary_items": 1}) as limited_items:
        with limited_items.scenario("capped-items") as sc:
            for idx in range(64):
                sc.check(f"c_{idx}", "pass")
        li_health = limited_items.health()
        assert li_health is not None
        assert li_health.ordinary.max_slots == 1
        assert li_health.reason_counts["capacity"] > 0

    proxy_path = tmp_path / "explicit_proxy.sqlite"
    with BehaviorRecorder(proxy_path, limits=MappingProxyType({"ordinary_items": 32})) as proxy_rec:
        p_health = proxy_rec.health()
        assert p_health is not None and p_health.ordinary.max_slots == 32
        with proxy_rec.scenario("proxy") as sc:
            assert sc.check("ok", "pass").status == "accepted"
    assert assert_evidence(proxy_rec)["data"]["status"] == "pass"

    # 3. Invalid limits= raises ValueError eagerly with zero directory creation in active and disabled modes.
    missing_dir = tmp_path / "no_dir_created"
    for bad_limits in (
        {"ordinary_items": 0},
        {"ordinary_items": -1},
        {"ordinary_items": True},
        {"ordinary_items": 1.5},
        {"unsupported_key": 1},
        "not-a-mapping",
        [("ordinary_items", 1)],
    ):
        with pytest.raises(ValueError):
            BehaviorRecorder(str(missing_dir) + os.sep, limits=bad_limits)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            BehaviorRecorder(str(missing_dir) + os.sep, limits=bad_limits, enabled=False)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            BehaviorRecorder(None, limits=bad_limits)  # type: ignore[arg-type]
    assert not missing_dir.exists()
