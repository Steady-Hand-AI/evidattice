"""Focused tests for host observation kinds and controller-only pytest11 recording."""
from contextlib import closing, contextmanager
import importlib.metadata
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from textwrap import dedent

from evidattice import MISSING, Recorder


def _plugin_autoloaded() -> bool:
    return any(ep.name == "evidattice" for ep in importlib.metadata.entry_points(group="pytest11"))


def _run_pytest(cwd: Path, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD")}
    if extra_env:
        env.update(extra_env)
    plugin_args = () if _plugin_autoloaded() else ("-p", "evidattice.pytest_scope")
    return subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", *plugin_args, *args],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=60,
    )


@contextmanager
def _open_v6(path: Path, *, sole_file: bool = True):
    assert path.is_file()
    assert not any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
    if sole_file:
        assert sorted(p.name for p in path.parent.iterdir()) == [path.name]
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("PRAGMA application_id").fetchone() == (0,)
        assert db.execute("PRAGMA user_version").fetchone() == (6,)
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT count(*) FROM operations").fetchone() == (0,)
        yield db


def _write_suite(root: Path, filename: str, content: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    target = root / filename
    target.write_text(dedent(content).lstrip("\n"), encoding="utf-8")
    return target


def test_host_observation_kinds_on_core_recorder(tmp_path: Path) -> None:
    path = tmp_path / "host_kinds.sqlite"
    rec = Recorder(path, capture="content", coverage={"producers": {"model": None, "host": "unit-host", "mcp": None}})
    with rec.turn("host-kinds") as turn:
        scope = turn.scope
        assert rec.observe("host.operation", scope=scope, payload={"k": 1},
                           facts={"name": "op.ok", "duration_ms": 12.5}).status == "accepted"
        assert rec.observe("host.operation", scope=scope, facts={
            "name": "op.retry", "state": "skip", "error_type": "ValueError", "rerun": True,
        }).status == "accepted"
        assert rec.observe("host.measurement", scope=scope, payload="10",
                           facts={"name": "subtotal", "unit": "USD", "value_type": "decimal"}).status == "accepted"
        assert rec.observe("host.measurement", scope=scope, payload=MISSING,
                           facts={"name": "tax", "state": "missing", "reason": "uncomputed"}).status == "accepted"
        assert rec.observe("host.check", scope=scope, payload={"n": 1},
                           facts={"name": "nonnegative", "state": "pass"}).status == "accepted"
        assert rec.observe("host.check", scope=scope,
                           facts={"name": "budget", "state": "fail", "reason": "exceeded"}).status == "accepted"
        for kind, bad_facts in (
            ("host.operation", {"name": ""}), ("host.operation", {"name": "op", "state": "unknown"}),
            ("host.operation", {"name": "op", "duration_ms": True}), ("host.operation", {"name": "op", "duration_ms": -1}),
            ("host.operation", {"name": "op", "duration_ms": float("nan")}), ("host.operation", {"name": "op", "rerun": "yes"}),
            ("host.measurement", {"name": None}), ("host.measurement", {"name": "m", "state": "bad"}),
            ("host.measurement", {"name": "m", "unit": 5}),
            ("host.check", {"name": "c"}), ("host.check", {"name": "c", "state": "ok"}),
        ):
            assert rec.observe(kind, scope=scope, facts=bad_facts).reason == "invalid_input"
    assert rec.close().portable
    with _open_v6(path) as db:
        rows = db.execute(
            "SELECT e.kind, e.boundary, e.name, e.state, e.details_json, a.body_text "
            "FROM events e LEFT JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_id=e.payload_ref ORDER BY e.sequence"
        ).fetchall()
        assert [(r[0], r[1], r[2], r[3], r[5]) for r in rows] == [
            ("host.operation", "host", "op.ok", "ok", '{"k":1}'),
            ("host.operation", "host", "op.retry", "skip", None),
            ("host.measurement", "host", "subtotal", "present", '"10"'),
            ("host.measurement", "host", "tax", "missing", None),
            ("host.check", "host", "nonnegative", "pass", '{"n":1}'),
            ("host.check", "host", "budget", "fail", None),
        ]
        assert json.loads(rows[0][4])["duration_ms"] == 12.5
        assert json.loads(rows[1][4])["rerun"] is True and json.loads(rows[1][4])["error_type"] == "ValueError"
        assert json.loads(rows[2][4])["unit"] == "USD" and json.loads(rows[2][4])["value_type"] == "decimal"
        assert json.loads(rows[3][4])["reason"] == "uncomputed" and json.loads(rows[5][4])["reason"] == "exceeded"


def test_importing_evidattice_does_not_import_pytest(tmp_path: Path) -> None:
    target = tmp_path / "core_only.sqlite"
    code = dedent("""
        import importlib.abc, sys
        class BlockPytest(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname.partition(".")[0] in {"pytest", "_pytest", "pluggy"}:
                    raise ModuleNotFoundError(fullname)
                return None
        sys.meta_path.insert(0, BlockPytest())
        from evidattice import Recorder
        rec = Recorder(sys.argv[1], capture="content", coverage={"producers": {"model": None, "host": "h", "mcp": None}})
        with rec.turn("p") as t:
            rec.observe("host.check", scope=t.scope, facts={"name": "ok", "state": "pass"})
        assert rec.close().portable
    """)
    res = subprocess.run([sys.executable, "-B", "-c", code, str(target)], cwd=tmp_path, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    with _open_v6(target):
        pass


def test_inert_default_serial_append_scenario_and_agent_isolation(tmp_path: Path) -> None:
    suite, rec_dir, agent_db = tmp_path / "suite", tmp_path / "rec", tmp_path / "agent.sqlite"
    rec_dir.mkdir()
    _write_suite(suite, "test_serial.py", f"""
        from decimal import Decimal
        import pytest
        from evidattice.easy import AgentRecorder
        def test_scenario(evidattice_scenario):
            with evidattice_scenario.operation("compute", payload={{"step": 1}}):
                assert evidattice_scenario.observe_call("add", lambda a, b: a + b, 2, 3) == 5
            with pytest.raises(RuntimeError, match="native-boom"):
                evidattice_scenario.observe_call("boom", lambda: (_ for _ in ()).throw(RuntimeError("native-boom")))
            evidattice_scenario.measure("subtotal", Decimal("10.00"), unit="USD")
            evidattice_scenario.measure("tax", state="missing", reason="not_computed")
            evidattice_scenario.measure("bad_payload", object())
            evidattice_scenario.check("total_ok", "pass", payload={{"total": 5}})
        def test_fails():
            assert 1 == 2
        def test_skips():
            pytest.skip("intentional")
        def test_isolated_agent():
            with AgentRecorder({str(agent_db)!r}) as rec:
                with rec.conversation("unit").turn("isolated") as turn:
                    assert turn is not None
    """)
    off = _run_pytest(suite, "test_serial.py")
    assert off.returncode == 1 and list(rec_dir.iterdir()) == []
    agent_db.unlink()
    recording = rec_dir / "run.sqlite"
    for _ in range(2):
        on = _run_pytest(suite, f"--evidattice-recording={recording}", "test_serial.py")
        assert on.returncode == off.returncode == 1, on.stdout + on.stderr
    with _open_v6(recording) as db:
        runs = db.execute("SELECT close_state, environment_json, coverage_json FROM runs ORDER BY rowid").fetchall()
        assert len(runs) == 2 and all(r[0] == "clean" for r in runs)
        assert json.loads(runs[0][1]) == {"runner": "pytest"}
        assert json.loads(runs[0][2])["producers"] == {"model": None, "host": "evidattice.pytest", "mcp": None}
        outcomes = dict(db.execute(
            "SELECT dataset_item_id, host_outcome FROM turns WHERE run_id=(SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 1)"
        ).fetchall())
        assert outcomes == {
            "test_serial.py::test_scenario": "passed", "test_serial.py::test_fails": "failed",
            "test_serial.py::test_skips": "skipped", "test_serial.py::test_isolated_agent": "passed",
        }
        meas = db.execute(
            "SELECT e.name, e.state, json_extract(e.details_json, '$.value_type'), a.body_text "
            "FROM events e LEFT JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_id=e.payload_ref "
            "WHERE e.kind='host.measurement' AND e.run_id=(SELECT run_id FROM runs ORDER BY rowid LIMIT 1) ORDER BY e.sequence"
        ).fetchall()
        assert meas == [("subtotal", "present", "decimal", '"10"'), ("tax", "missing", None, None)]
        ops = db.execute(
            "SELECT name, state, json_extract(details_json, '$.error_type') FROM events "
            "WHERE kind='host.operation' AND name IN ('compute','add','boom') "
            "AND run_id=(SELECT run_id FROM runs ORDER BY rowid LIMIT 1) ORDER BY sequence"
        ).fetchall()
        assert ops == [("add", "ok", None), ("compute", "ok", None), ("boom", "error", "RuntimeError")]
        assert db.execute("SELECT count(*) FROM events WHERE kind='host.check' AND name='total_ok' AND state='pass'").fetchone() == (2,)
    with _open_v6(agent_db, sole_file=False) as db:
        assert db.execute("SELECT count(*) FROM runs").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM turns").fetchone() == (2,)


def test_reruns_records_intermediate_retries_without_false_fail(tmp_path: Path) -> None:
    suite, rec_dir, counter = tmp_path / "suite", tmp_path / "rec", tmp_path / "count.txt"
    rec_dir.mkdir()
    _write_suite(suite, "test_flaky.py", f"""
        from pathlib import Path
        def test_flaky():
            p = Path({str(counter)!r})
            n = int(p.read_text()) + 1 if p.exists() else 1
            p.write_text(str(n))
            assert n >= 2
        def test_steady():
            assert True
    """)
    recording = rec_dir / "reruns.sqlite"
    res = _run_pytest(suite, "--reruns=2", f"--evidattice-recording={recording}", "test_flaky.py")
    assert res.returncode == 0, res.stdout + res.stderr
    with _open_v6(recording) as db:
        assert db.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]
        assert db.execute("SELECT dataset_item_id, repeat_index, host_outcome FROM turns ORDER BY rowid").fetchall() == [
            ("test_flaky.py::test_flaky", 0, "rerun"),
            ("test_flaky.py::test_flaky", 1, "passed"),
            ("test_flaky.py::test_steady", 0, "passed"),
        ]
        events = db.execute(
            "SELECT t.repeat_index, e.name, e.state, json_extract(e.details_json, '$.rerun') "
            "FROM events e JOIN turns t USING(run_id, turn_id) "
            "WHERE t.dataset_item_id='test_flaky.py::test_flaky' ORDER BY e.sequence"
        ).fetchall()
        assert events == [(0, "pytest.call", "skip", 1), (1, "pytest.call", "ok", None)]
        assert db.execute("SELECT count(*) FROM events WHERE state='error'").fetchone() == (0,)


def test_xdist_parallel_append_and_zero_worker_files(tmp_path: Path) -> None:
    suite, rec_dir, worker_tmp = tmp_path / "suite", tmp_path / "rec", tmp_path / "worker_tmp"
    agent_db = tmp_path / "agent_xdist.sqlite"
    rec_dir.mkdir()
    worker_tmp.mkdir()
    _write_suite(suite, "test_parallel.py", f"""
        from decimal import Decimal
        from evidattice.easy import AgentRecorder
        def test_one(evidattice_scenario):
            assert evidattice_scenario.observe_call("double", lambda x: x * 2, 21) == 42
            evidattice_scenario.measure("score", Decimal("9.50"), unit="pts")
            evidattice_scenario.check("passed_gate", "pass")
        def test_two():
            assert 2 + 2 == 4
        def test_three():
            assert 1 == 2
        def test_four():
            with AgentRecorder({str(agent_db)!r}) as rec:
                with rec.conversation("xdist").turn("worker-isolated"):
                    pass
    """)
    recording = rec_dir / "xdist.sqlite"
    for _ in range(2):
        res = _run_pytest(suite, "-n", "2", "-p", "no:rerunfailures",
                          f"--evidattice-recording={recording}", "test_parallel.py",
                          extra_env={"TMPDIR": str(worker_tmp)})
        assert res.returncode == 1, res.stdout + res.stderr
    assert list(worker_tmp.rglob("*.sqlite*")) == []
    with _open_v6(recording) as db:
        assert db.execute("SELECT close_state FROM runs").fetchall() == [("clean",), ("clean",)]
        assert db.execute("SELECT count(*) FROM turns").fetchone() == (8,)
        latest = dict(db.execute(
            "SELECT dataset_item_id, host_outcome FROM turns "
            "WHERE run_id=(SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 1)"
        ).fetchall())
        assert latest == {
            "test_parallel.py::test_one": "passed", "test_parallel.py::test_two": "passed",
            "test_parallel.py::test_three": "failed", "test_parallel.py::test_four": "passed",
        }
        workers = {json.loads(c)["worker"] for (c,) in db.execute("SELECT conditions_json FROM turns")}
        assert workers <= {"gw0", "gw1"} and bool(workers)
        assert db.execute("SELECT count(*) FROM events WHERE kind='host.operation' AND name='double' AND state='ok'").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM events WHERE kind='host.measurement' AND name='score'").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM events WHERE kind='host.check' AND name='passed_gate' AND state='pass'").fetchone() == (2,)
    with _open_v6(agent_db, sole_file=False) as db:
        assert db.execute("SELECT count(*) FROM runs").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM turns").fetchone() == (2,)


def test_xdist_crashed_worker_marks_run_incomplete(tmp_path: Path) -> None:
    suite, rec_dir = tmp_path / "suite", tmp_path / "rec"
    rec_dir.mkdir()
    _write_suite(suite, "test_crash.py", "import os\ndef test_healthy():\n    assert True\ndef test_crash():\n    os._exit(1)\n")
    recording = rec_dir / "crash.sqlite"
    res = _run_pytest(suite, "-n", "2", "-p", "no:rerunfailures", f"--evidattice-recording={recording}", "test_crash.py")
    assert res.returncode != 0
    with _open_v6(recording) as db:
        assert db.execute("SELECT close_state FROM runs").fetchall() == [("incomplete",)]
        assert db.execute("SELECT dataset_item_id, host_outcome, capture_state FROM turns WHERE ended_at IS NULL").fetchall() == [
            ("test_crash.py::test_crash", "open", "partial"),
        ]
        assert db.execute("SELECT host_outcome FROM turns WHERE dataset_item_id='test_crash.py::test_healthy'").fetchall() == [("passed",)]


def test_foreign_target_refused_and_recorder_interleaving(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    _write_suite(suite, "test_ok.py", "def test_ok():\n    assert True\n")
    foreign = tmp_path / "foreign.sqlite"
    foreign.write_bytes(b"not a sqlite recording")
    assert _run_pytest(suite, f"--evidattice-recording={foreign}", "test_ok.py").returncode == 4
    assert foreign.read_bytes() == b"not a sqlite recording"
    assert not any(Path(str(foreign) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))

    dir_target = tmp_path / "dir_rec"
    assert _run_pytest(suite, f"--evidattice-recording={dir_target}{os.sep}", "test_ok.py").returncode == 0
    with _open_v6(dir_target / "evidattice.sqlite") as db:
        assert db.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]

    for order in ("recorder_first", "pytest_first"):
        bucket = tmp_path / order
        bucket.mkdir()
        target = bucket / "shared.sqlite"
        def write_core():
            rec = Recorder(target, capture="content", coverage={"producers": {"model": None, "host": "core", "mcp": None}})
            with rec.turn("core-turn"):
                pass
            assert rec.close().portable
        if order == "recorder_first":
            write_core()
            assert _run_pytest(suite, f"--evidattice-recording={target}", "test_ok.py").returncode == 0
        else:
            assert _run_pytest(suite, f"--evidattice-recording={target}", "test_ok.py").returncode == 0
            write_core()
        with _open_v6(target) as db:
            producers = [json.loads(c)["producers"]["host"] for (c,) in db.execute("SELECT coverage_json FROM runs ORDER BY rowid")]
            assert producers == (["core", "evidattice.pytest"] if order == "recorder_first" else ["evidattice.pytest", "core"])
            assert db.execute("SELECT close_state FROM runs").fetchall() == [("clean",), ("clean",)]


def test_surrogate_nodeid_and_observe_call_kwarg_parity(tmp_path: Path) -> None:
    suite, rec_dir = tmp_path / "suite", tmp_path / "rec"
    rec_dir.mkdir()
    _write_suite(suite, "test_surrogate.py", """
        import pytest

        def target_fn(*, name, fn):
            return (name, fn)

        @pytest.mark.parametrize("val", ["\\ud800"], ids=["surrogate-\\ud800"])
        def test_surrogate_and_kwargs(evidattice_scenario, val):
            assert len(val) == 1
            result = evidattice_scenario.observe_call("kwarg-safe", target_fn, name="x", fn="y")
            assert result == ("x", "y")
    """)
    recording = rec_dir / "surrogate.sqlite"
    res = _run_pytest(suite, f"--evidattice-recording={recording}", "test_surrogate.py")
    assert res.returncode == 0, res.stdout + res.stderr
    with _open_v6(recording) as db:
        assert db.execute("SELECT close_state, dropped_events, writer_errors FROM runs").fetchall() == [("clean", 0, 0)]
        turns = db.execute("SELECT dataset_item_id, host_outcome, capture_state FROM turns").fetchall()
        assert len(turns) == 1
        assert turns[0][1:] == ("passed", "complete")
        assert turns[0][0].encode("utf-8")
        ops = db.execute(
            "SELECT name, state FROM events WHERE kind='host.operation' ORDER BY sequence"
        ).fetchall()
        assert ("kwarg-safe", "ok") in ops and ("pytest.call", "ok") in ops


def test_pytest_scope_imports_without_pytest_installed(tmp_path: Path) -> None:
    code = dedent("""
        import importlib.abc, sys
        from decimal import Decimal

        class BlockPytest(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname.partition(".")[0] in {"pytest", "_pytest", "pluggy"}:
                    raise ModuleNotFoundError(fullname)
                return None

        sys.meta_path.insert(0, BlockPytest())
        import evidattice.pytest_scope as mod
        assert mod.__all__ == ["evidattice_scenario"]
        assert callable(mod.evidattice_scenario)
        proxy = mod._ScenarioProxy(None)
        for bad in (
            lambda: proxy.check("c", state="failed"),
            lambda: proxy.measure("m", float("nan")),
            lambda: proxy.measure("m", Decimal("NaN")),
        ):
            try:
                bad()
            except ValueError:
                pass
            else:
                raise AssertionError("expected ValueError")
    """)
    res = subprocess.run([sys.executable, "-B", "-c", code], cwd=tmp_path, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr


def test_shared_directory_lazy_flush_overwrite_and_no_verdict_shadowing(tmp_path: Path) -> None:
    from evidattice import AgentRecorder, inspect

    suite, rec_dir = tmp_path / "suite", tmp_path / "shared_dir"
    rec_dir.mkdir()
    # Seed an existing canonical recording so preflight must validate with zero sidecars.
    with AgentRecorder(str(rec_dir) + os.sep) as seed:
        conv = seed.conversation("seed")
        with conv.turn("seed"):
            with conv.model_call({"messages": [{"role": "user", "content": "seed"}]}) as call:
                call.done({"content": "ok"})
    assert (rec_dir / "evidattice.sqlite").is_file()

    _write_suite(suite, "test_shared.py", f"""
        from decimal import Decimal
        import os
        import pytest
        from evidattice import AgentRecorder, assert_evidence

        REC_DIR = {str(rec_dir)!r} + os.sep

        def test_in_test_agent_overwrite():
            rec = AgentRecorder(REC_DIR, mode="overwrite")
            rec.start()
            try:
                conv = rec.conversation("ov")
                with conv.turn("hi"):
                    with conv.model_call({{"messages": [{{"role": "user", "content": "hi"}}]}} ) as call:
                        call.done({{"content": "hello"}})
            finally:
                closed = rec.close()
            assert closed is not None and closed.portable and closed.run_close_state == "clean"
            assert assert_evidence(rec)["data"]["status"] == "pass"

        def test_in_test_agent_append():
            rec = AgentRecorder(REC_DIR)
            rec.start()
            try:
                conv = rec.conversation("ap")
                with conv.turn("ping"):
                    with conv.model_call({{"messages": [{{"role": "user", "content": "ping"}}]}} ) as call:
                        call.done({{"content": "pong"}})
            finally:
                closed = rec.close()
            assert closed is not None and closed.portable and closed.run_close_state == "clean"
            assert assert_evidence(rec)["data"]["status"] == "pass"

        def test_scenario_payloads_and_failure(evidattice_scenario):
            with evidattice_scenario.operation("opaque_ok", payload=object()):
                pass
            with pytest.raises(RuntimeError, match="op-boom"):
                with evidattice_scenario.operation("opaque_err", payload=object()):
                    raise RuntimeError("op-boom")
            evidattice_scenario.check("rich_fail", state="fail", payload=("pair", Decimal("1.50")))
            evidattice_scenario.check("opaque_fail", state="fail", payload=object())
            assert False
    """)
    res = _run_pytest(suite, f"--evidattice-recording={rec_dir}{os.sep}", "test_shared.py")
    assert res.returncode == 1, res.stdout + res.stderr

    db_path = rec_dir / "evidattice.sqlite"
    with _open_v6(db_path) as db:
        runs = db.execute("SELECT run_id, close_state, dropped_events, coverage_json FROM runs ORDER BY rowid").fetchall()
        assert len(runs) == 3
        producers = [json.loads(r[3])["producers"]["host"] for r in runs]
        assert producers == ["easy.host", "easy.host", "evidattice.pytest"]
        assert all(r[1] == "clean" and r[2] == 0 for r in runs)
        pytest_run_id = runs[-1][0]
        agent_run_ids = [runs[0][0], runs[1][0]]
        checks = db.execute(
            "SELECT e.name, e.state, a.body_text, a.omitted_reason "
            "FROM events e LEFT JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_id=e.payload_ref "
            "WHERE e.run_id=? AND e.kind='host.check' ORDER BY e.sequence",
            (pytest_run_id,),
        ).fetchall()
        assert checks == [
            ("rich_fail", "fail", '["pair","1.5"]', None),
            ("opaque_fail", "fail", None, "unexposed"),
        ]
        ops = db.execute(
            "SELECT name, state FROM events WHERE run_id=? AND kind='host.operation' "
            "AND name IN ('opaque_ok', 'opaque_err') ORDER BY sequence",
            (pytest_run_id,),
        ).fetchall()
        assert ops == [("opaque_ok", "ok"), ("opaque_err", "error")]

    # Latest run is r_pytest -> gate DIR/ returns FAIL (no verdict shadowing).
    latest_gate = inspect.gate(rec_dir)
    assert latest_gate["ok"] and latest_gate["scope"]["run_id"] == pytest_run_id
    assert latest_gate["data"]["status"] == "fail"
    # Inner agent runs remain individually passing.
    for agent_run_id in agent_run_ids:
        inner_gate = inspect.gate(rec_dir, run_id=agent_run_id)
        assert inner_gate["ok"] and inner_gate["data"]["status"] == "pass"


def test_scenario_proxy_eager_validation_rich_payloads_and_opaque_check_fail(tmp_path: Path) -> None:
    from evidattice import inspect

    suite, rec_dir = tmp_path / "suite", tmp_path / "rec"
    rec_dir.mkdir()
    _write_suite(suite, "test_epistemic.py", """
        from dataclasses import dataclass
        from datetime import date, datetime, time, timezone
        from decimal import Decimal
        import enum
        from pathlib import Path
        import uuid
        import pytest

        class Color(enum.Enum):
            RED = "red"

        @dataclass
        class Sample:
            amount: Decimal
            tags: tuple[str, ...]

        class ModelLike:
            def model_dump(self, mode=None):
                return {"mode": mode, "ok": True}

        def test_eager_validation(evidattice_scenario):
            with pytest.raises(ValueError):
                evidattice_scenario.check("c", state="failed")
            with pytest.raises(ValueError):
                evidattice_scenario.check("", state="pass")
            with pytest.raises(ValueError):
                evidattice_scenario.check("c", state="pass", reason=5)
            with pytest.raises(ValueError):
                evidattice_scenario.measure("m", float("nan"))
            with pytest.raises(ValueError):
                evidattice_scenario.measure("m", float("inf"))
            with pytest.raises(ValueError):
                evidattice_scenario.measure("m", Decimal("NaN"))
            with pytest.raises(ValueError):
                evidattice_scenario.measure("m", Decimal("-Infinity"))
            with pytest.raises(ValueError):
                evidattice_scenario.measure("m", 1, state="bad")
            with pytest.raises(ValueError):
                evidattice_scenario.measure("m", 1, unit=5)
            with pytest.raises(ValueError):
                evidattice_scenario.measure("m", 1, value_type=5)
            with pytest.raises(ValueError):
                evidattice_scenario.measure("m", 1, reason=5)
            with pytest.raises(ValueError):
                with evidattice_scenario.operation(""):
                    pass

        def test_rich_and_opaque_checks_never_silently_pass(evidattice_scenario):
            uid = uuid.UUID("12345678-1234-5678-1234-567812345678")
            rich = {
                "pair": (Decimal("2.50"), Color.RED),
                "uid": uid,
                "dt": datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
                "d": date(2026, 1, 2),
                "t": time(3, 4, 5),
                "path": Path("a/b"),
                "sample": Sample(Decimal("3.00"), ("x", "y")),
                "set_vals": {"b", "a"},
                "model": ModelLike(),
            }
            evidattice_scenario.measure("rich_meas", (Decimal("1.25"), "ok"))
            evidattice_scenario.measure("bad_payload", object())
            evidattice_scenario.check("guard_rich", state="fail", payload=rich)
            evidattice_scenario.check("guard_opaque", state="fail", payload=object())
    """)

    # Even with --evidattice-recording omitted, validation runs eagerly and zero files are created.
    off = _run_pytest(suite, "test_epistemic.py")
    assert off.returncode == 0, off.stdout + off.stderr
    assert list(rec_dir.iterdir()) == []

    # With recording enabled, pytest tests pass, yet failing checks MUST cause gate FAIL.
    recording = rec_dir / "epistemic.sqlite"
    on = _run_pytest(suite, f"--evidattice-recording={recording}", "test_epistemic.py")
    assert on.returncode == 0, on.stdout + on.stderr
    with _open_v6(recording) as db:
        assert db.execute("SELECT close_state, dropped_events FROM runs").fetchall() == [("clean", 0)]
        meas = db.execute(
            "SELECT e.name, a.body_text FROM events e "
            "LEFT JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_id=e.payload_ref "
            "WHERE e.kind='host.measurement' ORDER BY e.sequence"
        ).fetchall()
        assert meas == [("rich_meas", '["1.25","ok"]')]
        checks = db.execute(
            "SELECT e.name, e.state, a.body_text FROM events e "
            "LEFT JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_id=e.payload_ref "
            "WHERE e.kind='host.check' ORDER BY e.sequence"
        ).fetchall()
        assert [(c[0], c[1]) for c in checks] == [("guard_rich", "fail"), ("guard_opaque", "fail")]
        parsed = json.loads(checks[0][2])
        assert parsed["pair"] == ["2.5", "red"]
        assert parsed["uid"] == "12345678-1234-5678-1234-567812345678"
        assert parsed["sample"] == {"amount": "3", "tags": ["x", "y"]}
        assert parsed["set_vals"] == ["a", "b"]
        assert parsed["model"] == {"mode": "json", "ok": True}
        assert checks[1][2] is None

    gate_res = inspect.gate(recording)
    assert gate_res["ok"] and gate_res["data"]["status"] == "fail"


def test_preflight_refuses_corrupt_schema7_and_symlink_targets_without_sidecars(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    _write_suite(suite, "test_ok.py", "def test_ok():\n    assert True\n")

    corrupt = tmp_path / "corrupt.sqlite"
    corrupt_bytes = b"SQLite format 3\x00" + b"\xff" * 200
    corrupt.write_bytes(corrupt_bytes)
    assert _run_pytest(suite, f"--evidattice-recording={corrupt}", "test_ok.py").returncode == 4
    assert corrupt.read_bytes() == corrupt_bytes
    assert not any(Path(str(corrupt) + s).exists() for s in ("-wal", "-shm", "-journal"))

    schema7 = tmp_path / "schema7.sqlite"
    with closing(sqlite3.connect(schema7)) as db:
        db.execute("PRAGMA application_id = 0x46524248")
        db.execute("PRAGMA user_version = 7")
        db.execute("CREATE TABLE runs(run_id TEXT PRIMARY KEY)")
        db.commit()
    schema7_before = schema7.read_bytes()
    assert _run_pytest(suite, f"--evidattice-recording={schema7}", "test_ok.py").returncode == 4
    assert schema7.read_bytes() == schema7_before
    assert not any(Path(str(schema7) + s).exists() for s in ("-wal", "-shm", "-journal"))

    zero = tmp_path / "zero.sqlite"
    zero.write_bytes(b"")
    assert _run_pytest(suite, f"--evidattice-recording={zero}", "test_ok.py").returncode == 4
    assert zero.read_bytes() == b""

    link = tmp_path / "link.sqlite"
    link.symlink_to(tmp_path / "real.sqlite")
    assert _run_pytest(suite, f"--evidattice-recording={link}", "test_ok.py").returncode == 4
    assert not (tmp_path / "real.sqlite").exists()

    assert _run_pytest(suite, f"--evidattice-recording={tmp_path / 'missing_parent' / 'out.sqlite'}", "test_ok.py").returncode == 4


def test_behavior_recorder_shared_dir_inside_pytest_both_orders(tmp_path: Path) -> None:
    from evidattice import inspect

    for mode_order in ("pass_inner_fail_outer", "fail_inner_pass_outer"):
        suite = tmp_path / f"suite_{mode_order}"
        rec_dir = tmp_path / f"rec_{mode_order}"
        rec_dir.mkdir()
        inner_state = "pass" if mode_order == "pass_inner_fail_outer" else "fail"
        outer_assert = "assert False" if mode_order == "pass_inner_fail_outer" else "assert True"
        _write_suite(suite, "test_beh_shared.py", f"""
            import os
            import pytest
            from evidattice import BehaviorRecorder, EvidenceReadError, assert_evidence

            REC_DIR = {str(rec_dir)!r} + os.sep
            INNER_STATE = {inner_state!r}

            def test_inner_behavior():
                rec = BehaviorRecorder(REC_DIR)
                with rec.scenario("inner") as sc:
                    sc.check("c", state=INNER_STATE)
                closed = rec.close()
                assert closed is not None and closed.portable and closed.run_close_state == "clean"
                if INNER_STATE == "pass":
                    assert assert_evidence(rec)["scope"]["run_id"] == rec.run_id
                else:
                    with pytest.raises(AssertionError, match="VERDICT: FAIL"):
                        assert_evidence(rec)

            def test_disabled_behavior():
                with BehaviorRecorder(None) as disabled:
                    assert disabled.path is None and disabled.run_id is None
                    with disabled.scenario("noop") as sc:
                        assert sc.observe_call("fn", lambda: 7) == 7
                with pytest.raises(EvidenceReadError) as caught:
                    assert_evidence(disabled)
                assert caught.value.reason == "recording_disabled"

            def test_outer_verdict():
                {outer_assert}
        """)
        res = _run_pytest(suite, f"--evidattice-recording={rec_dir}{os.sep}", "test_beh_shared.py")
        expected_rc = 1 if mode_order == "pass_inner_fail_outer" else 0
        assert res.returncode == expected_rc, res.stdout + res.stderr

        db_path = rec_dir / "evidattice.sqlite"
        with _open_v6(db_path) as db:
            runs = db.execute("SELECT run_id, close_state, coverage_json FROM runs ORDER BY rowid").fetchall()
            assert [json.loads(r[2])["producers"]["host"] for r in runs] == ["evidattice.behavior", "evidattice.pytest"]
            assert [r[1] for r in runs] == ["clean", "clean"]
            inner_run_id, outer_run_id = runs[0][0], runs[1][0]

        outer_gate = inspect.gate(rec_dir)
        assert outer_gate["ok"] and outer_gate["scope"]["run_id"] == outer_run_id
        assert outer_gate["data"]["status"] == ("fail" if mode_order == "pass_inner_fail_outer" else "pass")
        inner_gate = inspect.gate(rec_dir, run_id=inner_run_id)
        assert inner_gate["ok"] and inner_gate["data"]["status"] == inner_state


def test_large_suite_and_high_volume_staged_checks_scale_without_drops(tmp_path: Path) -> None:
    import types
    from evidattice import _config, inspect
    from evidattice.pytest_scope import _ControllerRecorder, _EVENTS_PROPERTY

    # Core DEFAULT_LIMITS remain untouched.
    assert _config.DEFAULT_LIMITS["ordinary_items"] == 256
    assert _config.DEFAULT_LIMITS["batch_items"] == 64

    # 1. Live pytest session targeting a shared directory with 300 parametrized tests,
    #    1 test staging 300 checks, and 1 test running a 400-scenario BehaviorRecorder loop.
    suite, rec_dir = tmp_path / "large_suite", tmp_path / "large_rec"
    rec_dir.mkdir()
    _write_suite(suite, "test_large_scale.py", f"""
        import os
        import pytest
        from evidattice import BehaviorRecorder, assert_evidence

        REC_DIR = {str(rec_dir)!r} + os.sep

        @pytest.mark.parametrize("idx", range(300))
        def test_many(idx):
            assert idx >= 0

        def test_many_staged_checks(evidattice_scenario):
            for idx in range(300):
                evidattice_scenario.check(f"chk_{{idx}}", "pass", payload={{"i": idx}})

        def test_in_test_behavior_fast_loop():
            with BehaviorRecorder(REC_DIR) as rec:
                for idx in range(400):
                    with rec.scenario(f"beh_{{idx}}") as sc:
                        assert sc.check("ok", "pass", payload={{"i": idx}}).status == "accepted"
            gated = assert_evidence(rec)
            assert gated["scope"]["run_id"] == rec.run_id and gated["data"]["status"] == "pass"
    """)
    live_db = rec_dir / "evidattice.sqlite"
    res = _run_pytest(suite, f"--evidattice-recording={rec_dir}{os.sep}", "test_large_scale.py")
    assert res.returncode == 0, res.stdout + res.stderr

    with _open_v6(live_db) as db:
        runs = db.execute(
            "SELECT run_id, close_state, dropped_events, writer_errors, coverage_json, policy_json "
            "FROM runs ORDER BY rowid"
        ).fetchall()
        assert len(runs) == 2
        assert [json.loads(r[4])["producers"]["host"] for r in runs] == ["evidattice.behavior", "evidattice.pytest"]
        beh_run_id, pytest_run_id = runs[0][0], runs[1][0]
        for _, close_state, dropped, writer_errors, _, policy_json in runs:
            policy = json.loads(policy_json)
            assert (close_state, dropped, writer_errors) == ("clean", 0, 0)
            assert policy["limits"]["ordinary_items"] == 4096
            assert policy["limits"]["batch_items"] == 256
            reasons = policy["health"]["reason_counts"]
            assert reasons["capacity"] == 0
            assert reasons["partial"] == 0
            assert reasons["turn_update_lost"] == 0
        assert db.execute("SELECT count(*) FROM artifacts WHERE omitted_reason='capacity'").fetchone() == (0,)
        assert db.execute(
            "SELECT count(*) FROM turns WHERE run_id=? AND host_outcome='returned' AND capture_state='complete'",
            (beh_run_id,),
        ).fetchone() == (400,)
        assert db.execute(
            "SELECT count(*) FROM turns WHERE run_id=? AND host_outcome='passed' AND capture_state='complete'",
            (pytest_run_id,),
        ).fetchone() == (302,)
        assert db.execute(
            "SELECT count(*) FROM events WHERE run_id=? AND kind='host.operation'",
            (pytest_run_id,),
        ).fetchone() == (302,)
        assert db.execute(
            "SELECT count(*) FROM events e JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_id=e.payload_ref "
            "WHERE e.run_id=? AND e.kind='host.check' AND a.body_text IS NOT NULL",
            (pytest_run_id,),
        ).fetchone() == (300,)

    live_gate = inspect.gate(rec_dir)
    assert live_gate["ok"] and live_gate["scope"]["run_id"] == pytest_run_id and live_gate["data"]["status"] == "pass"
    beh_gate = inspect.gate(rec_dir, run_id=beh_run_id)
    assert beh_gate["ok"] and beh_gate["data"]["status"] == "pass"

    # 2. Direct _ControllerRecorder(rec) with default 256-slot Recorder over 350 tests + 300 staged checks.
    direct_dir = tmp_path / "direct_rec"
    direct_dir.mkdir()
    direct_db = direct_dir / "direct_scale.sqlite"
    rec = Recorder(
        direct_db,
        capture="content",
        coverage={"producers": {"model": None, "host": "evidattice.pytest", "mcp": None}},
    )
    controller = _ControllerRecorder(rec)
    for idx in range(350):
        nodeid = f"test_direct.py::test_case[{idx}]"
        for when in ("setup", "call", "teardown"):
            controller.pytest_runtest_logreport(
                types.SimpleNamespace(nodeid=nodeid, when=when, outcome="passed", duration=0.001, user_properties=[])
            )
    staged = [
        {"kind": "host.check", "has_payload": True, "payload": {"i": idx}, "facts": {"name": f"chk_{idx}", "state": "pass"}}
        for idx in range(300)
    ]
    for when, props in (
        ("setup", []),
        ("call", [(_EVENTS_PROPERTY, staged)]),
        ("teardown", []),
    ):
        controller.pytest_runtest_logreport(
            types.SimpleNamespace(
                nodeid="test_direct.py::test_staged", when=when, outcome="passed", duration=0.001, user_properties=props,
            )
        )
    controller.close()

    health = rec.health()
    assert health.dropped_events == 0
    assert health.reason_counts["capacity"] == 0
    assert health.reason_counts["partial"] == 0
    assert health.reason_counts["turn_update_lost"] == 0

    with _open_v6(direct_db) as db:
        close_state, dropped, writer_errors, policy_json = db.execute(
            "SELECT close_state, dropped_events, writer_errors, policy_json FROM runs"
        ).fetchone()
        policy = json.loads(policy_json)
        assert (close_state, dropped, writer_errors) == ("clean", 0, 0)
        assert policy["limits"] == _config.DEFAULT_LIMITS
        assert policy["health"]["reason_counts"]["capacity"] == 0
        assert policy["health"]["reason_counts"]["partial"] == 0
        assert policy["health"]["reason_counts"]["turn_update_lost"] == 0
        assert db.execute("SELECT count(*) FROM artifacts WHERE omitted_reason='capacity'").fetchone() == (0,)
        assert db.execute(
            "SELECT count(*) FROM turns WHERE host_outcome='passed' AND capture_state='complete'"
        ).fetchone() == (351,)
        assert db.execute("SELECT count(*) FROM events WHERE kind='host.operation'").fetchone() == (351,)
        assert db.execute(
            "SELECT count(*) FROM events e JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_id=e.payload_ref "
            "WHERE e.kind='host.check' AND a.body_text IS NOT NULL"
        ).fetchone() == (300,)

    direct_gate = inspect.gate(direct_db)
    assert direct_gate["ok"] and direct_gate["data"]["status"] == "pass"
