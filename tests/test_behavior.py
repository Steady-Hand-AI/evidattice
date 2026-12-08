"""Exercise the installed behavior recorder against disposable SQLite files."""
from contextlib import closing, nullcontext
from decimal import Decimal
import json
import shutil
import sqlite3

import pytest

from evidattice import Recorder
from evidattice.behavior import BehaviorRecorder


@pytest.mark.parametrize("stable_link", [False, True], ids=["ordinary-path", "stable-directory-link"])
def test_behavior_facts_reopen_from_main_file_only(tmp_path, stable_link):
    class SyntheticFailure(Exception):
        pass

    parent = tmp_path
    if stable_link:
        target = tmp_path / "destination"
        target.mkdir()
        parent = tmp_path / "current"
        parent.symlink_to(target, target_is_directory=True)
    recording = parent / "behavior.sqlite"
    error = SyntheticFailure("synthetic exception text")
    integer_values = (-(2**63), 2**63 - 1, 2**53 - 1, 2**53, 2**53 + 1)
    decimal_values = (Decimal("9.00"), Decimal("10.00"), Decimal("9.000000000000000001"))
    with BehaviorRecorder(recording, project_id="project", suite_id="suite", build_id="build") as recorder:
        with recorder.scenario("arithmetic", version="1", conditions={"attempt": 1}) as execution:
            with execution.operation("sum"):
                result = sum((10, 20, 12))
            assert result == 42
            for index, value in enumerate(integer_values):
                execution.measure(f"integer-{index}", value, value_type="int")
            for index, value in enumerate(decimal_values):
                execution.measure(f"amount-{index}", value, value_type="decimal")
            execution.measure("flag", True, value_type="bool")
            execution.measure("ratio", 0.125, value_type="real")
            execution.measure("label", "synthetic π", value_type="text")
            execution.measure("reference", None, value_type="null")
        with pytest.raises(SyntheticFailure) as raised:
            with recorder.scenario("arithmetic", version="1", conditions={"attempt": 2}) as execution:
                execution.measure("flag", False, value_type="bool")
                execution.measure("reference", value_type="null", status="missing", reason="not supplied")
                execution.measure("label", value_type="text", status="redacted", reason="policy withheld")
                with execution.operation("read"):
                    raise error
        assert raised.value is error
        with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as connection:
            expected_run_id, = connection.execute("SELECT run_id FROM runs").fetchone()

    assert not any(parent.glob("behavior.sqlite-*"))
    folder = tmp_path / "main-only"
    folder.mkdir()
    copy = folder / recording.name
    shutil.copyfile(recording, copy)
    assert list(folder.iterdir()) == [copy]
    with closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)) as connection:
        assert connection.execute("PRAGMA application_id").fetchone() == (0x46524248,)
        assert connection.execute("PRAGMA user_version").fetchone() == (7,)
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        run_id, project, suite, build, close_state, ended_at = connection.execute(
            "SELECT run_id, project_id, suite_id, build_id, close_state, ended_at FROM runs"
        ).fetchone()
        assert run_id == expected_run_id
        assert (project, suite, build, close_state) == ("project", "suite", "build", "clean")
        assert ended_at
        executions = connection.execute(
            "SELECT run_id, execution_id, scenario_id, scenario_version, conditions_json, ended_at "
            "FROM scenario_executions"
        ).fetchall()
        assert len(executions) == 2
        assert {row[0] for row in executions} == {run_id}
        assert {row[2:4] for row in executions} == {("arithmetic", "1")}
        assert all(row[5] for row in executions)
        execution_ids = {json.loads(row[4])["attempt"]: row[1] for row in executions}
        assert set(execution_ids) == {1, 2}
        assert len(set(execution_ids.values())) == 2

        operations = connection.execute(
            "SELECT o.execution_id, o.status, o.exception_type, o.elapsed_ns, "
            "o.start_event_id, o.end_event_id, start.kind, finish.kind "
            "FROM operations AS o "
            "JOIN events AS start ON (start.run_id, start.execution_id, start.event_id) = "
            "                       (o.run_id, o.execution_id, o.start_event_id) "
            "JOIN events AS finish ON (finish.run_id, finish.execution_id, finish.event_id) = "
            "                        (o.run_id, o.execution_id, o.end_event_id)"
        ).fetchall()
        assert len(operations) == connection.execute("SELECT count(*) FROM operations").fetchone()[0] == 2
        operations_by_execution = {row[0]: row[1:] for row in operations}
        assert operations_by_execution[execution_ids[1]][:2] == ("returned", None)
        assert operations_by_execution[execution_ids[2]][0] == "exception"
        assert operations_by_execution[execution_ids[2]][1].endswith("SyntheticFailure")
        assert len({event_id for row in operations for event_id in row[4:6]}) == 4
        for row in operations:
            assert type(row[3]) is int and row[3] >= 0
            assert row[6] != row[7]

        rows = connection.execute(
            "SELECT m.execution_id, d.metric_key, m.value_type, m.status, m.reason, "
            "m.value_int, m.value_real, m.value_text, typeof(m.value_int), typeof(m.value_real), "
            "typeof(m.value_text), e.witness_class, e.family, m.definition_id "
            "FROM measurements AS m "
            "JOIN metric_definitions AS d ON d.definition_id = m.definition_id "
            "AND d.value_type = m.value_type AND d.grain = m.grain "
            "JOIN events AS e ON (e.run_id, e.execution_id, e.event_id, e.source_id) = "
            "                    (m.run_id, m.execution_id, m.witness_event_id, m.source_id)"
        ).fetchall()
        assert len(rows) == connection.execute("SELECT count(*) FROM measurements").fetchone()[0] == 15
        assert {row[11:13] for row in rows} == {("app_reported", "measurement")}
        by_execution_and_key = {(row[0], row[1]): row[2:] for row in rows}

        def measurement(attempt, key):
            return by_execution_and_key[(execution_ids[attempt], key)]

        for index, value in enumerate(integer_values):
            row = measurement(1, f"integer-{index}")
            assert row[:9] == ("int", "present", None, value, None, None, "integer", "null", "null")
            assert type(row[3]) is int
        for index, value in enumerate(decimal_values):
            row = measurement(1, f"amount-{index}")
            assert row[:5] == ("decimal", "present", None, None, None)
            assert row[6:9] == ("null", "null", "text")
            assert Decimal(row[5]) == value
        for attempt, value in ((1, 1), (2, 0)):
            assert measurement(attempt, "flag")[:9] == (
                "bool", "present", None, value, None, None, "integer", "null", "null",
            )
        assert measurement(1, "ratio")[:9] == (
            "real", "present", None, None, 0.125, None, "null", "real", "null",
        )
        assert measurement(1, "label")[:9] == (
            "text", "present", None, None, None, "synthetic π", "null", "null", "text",
        )
        assert measurement(1, "reference")[:9] == (
            "null", "present", None, None, None, None, "null", "null", "null",
        )
        assert measurement(2, "reference")[:9] == (
            "null", "missing", "not supplied", None, None, None, "null", "null", "null",
        )
        assert measurement(2, "label")[:9] == (
            "text", "redacted", "policy withheld", None, None, None, "null", "null", "null",
        )
        for key in ("flag", "reference", "label"):
            assert measurement(1, key)[-1] == measurement(2, key)[-1]
    assert str(error).encode() not in copy.read_bytes()


@pytest.mark.parametrize("replacement_kind, with_sidecars", [
    pytest.param("v7", False, id="previous-v7"),
    pytest.param("v6", False, id="previous-v6"),
    pytest.param("v7", True, id="v7-with-sidecars"),
    pytest.param("v6", True, id="v6-with-sidecars"),
    pytest.param("copy", False, id="other-inode-same-run"),
])
def test_behavior_close_rejects_retargeted_destination(tmp_path, replacement_kind, with_sidecars):
    owned = tmp_path / "owned"
    owned.mkdir()
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    link = tmp_path / "current"
    link.symlink_to(owned, target_is_directory=True)
    requested = link / "recording.sqlite"
    replacement = unrelated / requested.name

    if replacement_kind == "v6":
        old = Recorder(replacement, capture="metadata", coverage={
            "producers": {"model": None, "host": "test", "mcp": None}, "model_complete": False,
        })
        try:
            with old.turn({"input": "earlier"}):
                pass
        finally:
            assert old.close().portable
    elif replacement_kind == "v7":
        with BehaviorRecorder(replacement, build_id="earlier") as earlier:
            with earlier.scenario("earlier") as scenario:
                scenario.measure("amount", -1, value_type="int")

    recorder = BehaviorRecorder(requested, build_id="current")
    with recorder.scenario("current") as scenario:
        scenario.measure("amount", 42, value_type="int")
    if replacement_kind == "copy":
        with (
            closing(sqlite3.connect(requested.as_uri() + "?mode=ro", uri=True)) as source,
            closing(sqlite3.connect(replacement)) as destination,
        ):
            source.backup(destination)
            assert destination.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
            destination.execute("UPDATE runs SET close_state = 'clean', ended_at = '2026-01-01T00:00:00+00:00'")
            destination.commit()
    assert not requested.samefile(replacement)

    replacement_context = closing(sqlite3.connect(replacement)) if with_sidecars else nullcontext()
    with replacement_context as other:
        if other is not None:
            assert other.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            assert other.execute("PRAGMA wal_autocheckpoint=0").fetchone() == (0,)
            other.execute("UPDATE runs SET ended_at = '2026-01-01T00:00:00+00:00'")
            other.commit()
            assert {path.name for path in unrelated.iterdir()} == {
                "recording.sqlite", "recording.sqlite-shm", "recording.sqlite-wal",
            }
        before = {path.name: path.read_bytes() for path in unrelated.iterdir()}
        next_link = tmp_path / "next"
        next_link.symlink_to(unrelated, target_is_directory=True)
        next_link.replace(link)
        assert requested.samefile(replacement)
        for _ in range(2):
            with pytest.raises(RuntimeError):
                recorder.close()
            assert {path.name: path.read_bytes() for path in unrelated.iterdir()} == before


@pytest.mark.parametrize("statement", [
    pytest.param("PRAGMA application_id = 0", id="unexpected-application-id"),
    pytest.param("PRAGMA user_version = 6", id="unexpected-version"),
    pytest.param(
        "UPDATE runs SET run_id = 'different-run', close_state = 'clean', ended_at = '2026-01-01T00:00:00+00:00'",
        id="unexpected-run",
    ),
])
def test_behavior_close_rejects_unexpected_saved_identity_on_owned_file(tmp_path, statement):
    recording = tmp_path / "behavior.sqlite"
    recorder = BehaviorRecorder(recording)
    with closing(sqlite3.connect(recording)) as modifier:
        modifier.execute(statement)
        modifier.commit()
    for _ in range(2):
        with pytest.raises(RuntimeError):
            recorder.close()


def test_behavior_rejects_invalid_values_and_commits_the_valid_neighbor(tmp_path):
    recording = tmp_path / "rejections.sqlite"
    recorder = BehaviorRecorder(recording)
    try:
        with recorder.scenario("validation") as execution:
            invalid = (
                ("int", True),
                ("bool", 1),
                ("int", "42"),
                ("int", 2**63),
                ("int", -(2**63) - 1),
                ("real", float("inf")),
                ("real", float("-inf")),
                ("real", float("nan")),
                ("decimal", Decimal("Infinity")),
                ("decimal", Decimal("NaN")),
            )
            for value_type, value in invalid:
                with pytest.raises(ValueError):
                    execution.measure("count", value, value_type=value_type)
            with pytest.raises(ValueError):
                execution.measure("count", value_type="int", status="missing")
            with pytest.raises(ValueError):
                execution.measure("count", 9, value_type="int", status="redacted", reason="withheld")
            execution.measure("count", 42, value_type="int")
            with pytest.raises(ValueError):
                execution.measure("count", 9, value_type="int", unit="seconds")
    finally:
        recorder.close()
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as connection:
        assert connection.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]
        assert connection.execute(
            "SELECT status, value_int, value_real, value_text FROM measurements"
        ).fetchall() == [("present", 42, None, None)]
        assert connection.execute(
            "SELECT metric_key, value_type FROM metric_definitions"
        ).fetchall() == [("count", "int")]
        assert connection.execute(
            "SELECT count(*) FROM events WHERE family = 'measurement'"
        ).fetchone() == (1,)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
