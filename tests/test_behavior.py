"""Exercise the installed behavior recorder against disposable SQLite files."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from decimal import Decimal
from hashlib import sha256
import json
import shutil
import sqlite3
from threading import Event
from time import monotonic_ns

import pytest

from evidattice import Recorder, inspect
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


@pytest.fixture(scope="module")
def external_behavior_source(tmp_path_factory):
    path = tmp_path_factory.mktemp("external-behavior") / "valid.sqlite"
    with BehaviorRecorder(path) as recorder:
        with recorder.scenario("typed-values") as execution:
            execution.measure("null", None, value_type="null")
            execution.measure("flag", False, value_type="bool")
            execution.measure("large", 2**53 + 1, value_type="int")
            execution.measure("minimum", -(2**63), value_type="int")
            execution.measure("real", -0.125, value_type="real", scale="interval")
            execution.measure("text", "π" * 2048, value_type="text")
            execution.measure("decimal", Decimal("-9.000000000000000001"), value_type="decimal")
            execution.measure("decimal-max", Decimal("9" * 1024 + "e1024"), value_type="decimal")
            execution.measure("decimal-min", Decimal("1e-1024"), value_type="decimal")
            for status in ("missing", "redacted", "truncated", "invalid", "not_collected", "not_applicable"):
                execution.measure(status, value_type="int", status=status, reason="π" * 128)
            execution.measure("zz-count", 1, value_type="int", scale="count", unit="items")
    return path


def test_external_behavior_preserves_writer_value_boundaries(external_behavior_source):
    source = external_behavior_source
    original = source.read_bytes()
    result = inspect.runs(source)
    assert result["ok"] is False and result["data"] is None
    assert result["error"]["code"] == "incompatible_profile"
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader:
        values = {key: tuple(columns) for key, *columns in reader.execute(
            "SELECT d.metric_key, m.value_type, m.status, m.reason, m.value_int, m.value_real, m.value_text "
            "FROM measurements m JOIN metric_definitions d USING (definition_id)"
        )}
    assert values == {
        "null": ("null", "present", None, None, None, None),
        "flag": ("bool", "present", None, 0, None, None),
        "large": ("int", "present", None, 9007199254740993, None, None),
        "minimum": ("int", "present", None, -(2**63), None, None),
        "real": ("real", "present", None, None, -0.125, None),
        "text": ("text", "present", None, None, None, "π" * 2048),
        "decimal": ("decimal", "present", None, None, None, "-9.000000000000000001"),
        "decimal-max": ("decimal", "present", None, None, None, "9" * 1024 + "0" * 1024),
        "decimal-min": ("decimal", "present", None, None, None, "0." + "0" * 1023 + "1"),
        **{status: ("int", status, "π" * 128, None, None, None) for status in
           ("missing", "redacted", "truncated", "invalid", "not_collected", "not_applicable")},
        "zz-count": ("int", "present", None, 1, None, None),
    }
    assert type(values["flag"][3]) is int and type(values["large"][3]) is int
    assert type(values["real"][4]) is float
    assert source.read_bytes() == original
    assert list(source.parent.iterdir()) == [source]


def test_external_behavior_accepts_definition_with_matching_semantic_digest(tmp_path, external_behavior_source):
    recording = tmp_path / "external.sqlite"
    shutil.copyfile(external_behavior_source, recording)
    definition = {
        "namespace": "app", "metric_key": "zz-count", "metric_version": 1,
        "value_type": "int", "scale": "count", "unit": "attempts", "grain": "execution",
        "cardinality": "occurrences", "is_duration": 0,
        "aggregation": {"kind": "none"}, "population": {"scope": "execution", "coverage": "unknown"},
        "source": {"source_id": "application"}, "witness": {"class": "app_reported"},
        "retention": {"kind": "explicit"},
    }
    digest = sha256(json.dumps(definition, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()
    with closing(sqlite3.connect(recording)) as editor, editor:
        change = editor.execute(
            "UPDATE metric_definitions SET unit = ?, definition_hash = ?, population_json = ? WHERE metric_key = ?",
            ("attempts", digest, json.dumps(definition["population"], indent=2), "zz-count"),
        )
        assert change.rowcount == 1
        assert editor.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
        assert not editor.execute("PRAGMA foreign_key_check").fetchall()
    original = recording.read_bytes()
    assert inspect.runs(recording)["error"]["code"] == "incompatible_profile"
    assert recording.read_bytes() == original
    assert list(tmp_path.iterdir()) == [recording]


@pytest.mark.parametrize("table, key, mutation, checks_ok", [
    pytest.param("measurements", "zz-count", "value_int = -1", True, id="negative-count-after-valid-facts"),
    pytest.param("measurements", "large", "value_int = '9007199254740993'", False, id="numeric-text-in-int-column"),
    pytest.param("measurements", "flag", "value_int = 2", False, id="bool-outside-domain"),
    pytest.param("measurements", "real", "value_real = NULL, value_int = 1", False, id="wrong-value-column"),
    pytest.param("measurements", "real", "value_real = 1e999", False, id="infinite-real"),
    pytest.param("measurements", "null", "value_text = 'not-null'", False, id="present-null-with-value"),
    pytest.param("measurements", "text", "value_text = value_text || 'π'", True, id="text-exceeds-utf8-bound"),
    pytest.param("measurements", "text", "value_text = CAST(X'80' AS TEXT)", True, id="invalid-utf8"),
    pytest.param("measurements", "decimal", "value_text = '1e1'", True, id="noncanonical-exponent"),
    pytest.param("measurements", "decimal", "value_text = '9.00'", True, id="redundant-decimal-zeros"),
    pytest.param("measurements", "decimal", "value_text = '-0'", True, id="negative-zero-decimal"),
    pytest.param("measurements", "decimal-min", "value_text = '0' || value_text", False, id="leading-decimal-zero"),
    pytest.param("measurements", "decimal-min", "value_text = replace(value_text, '.', '.0')", True,
                 id="decimal-exponent-out-of-range"),
    pytest.param("measurements", "decimal-max", "value_text = '9' || value_text", True,
                 id="decimal-coefficient-out-of-range"),
    pytest.param("measurements", "missing", "reason = NULL", True, id="unavailable-no-reason"),
    pytest.param("measurements", "redacted", "reason = ''", True, id="unavailable-empty-reason"),
    pytest.param("measurements", "truncated", "reason = reason || 'π'", True, id="unavailable-long-reason"),
    pytest.param("measurements", "invalid", "value_int = 0", False, id="unavailable-with-value"),
    pytest.param("metric_definitions", "zz-count", "unit = 'seconds'", True, id="unit-under-stale-digest"),
    pytest.param("metric_definitions", "real", "scale = 'ratio'", True, id="scale-under-stale-digest"),
    pytest.param("metric_definitions", "real", "source_json = '{}'", True, id="source-under-stale-digest"),
])
def test_external_behavior_refuses_malformed_copy(tmp_path, external_behavior_source, table, key, mutation, checks_ok):
    source = external_behavior_source
    assert inspect.runs(source)["error"]["code"] == "incompatible_profile"
    damaged = tmp_path / "external.sqlite"
    shutil.copyfile(source, damaged)
    with closing(sqlite3.connect(damaged)) as editor:
        if not checks_ok:
            editor.execute("PRAGMA ignore_check_constraints = ON")
        change = editor.execute(
            f"UPDATE {table} SET {mutation} WHERE definition_id = "
            "(SELECT definition_id FROM metric_definitions WHERE metric_key = ?)",
            (key,),
        )
        assert change.rowcount == 1
        editor.commit()
        editor.execute("PRAGMA ignore_check_constraints = OFF")
        assert (editor.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)) is checks_ok
        assert editor.execute("PRAGMA foreign_key_check").fetchall() == []

    original = damaged.read_bytes()
    result = inspect.runs(damaged)
    assert result["ok"] is False and result["data"] is None and result["scope"] == {}
    assert result["error"]["code"] == "recording_unreadable"
    assert damaged.read_bytes() == original
    assert list(tmp_path.iterdir()) == [damaged]


@contextmanager
def _blocked_local_task():
    started, release, completed = Event(), Event(), Event()
    native_result = object()

    def work():
        started.set()
        release.wait()
        completed.set()
        return native_result

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(work)
        try:
            assert started.wait(5)
            yield future, completed
        finally:
            release.set()
        assert future.result(timeout=5) is native_result


@pytest.mark.parametrize(("native_outcome", "cutoff_kind"), [
    ("returned", "deadline"),
    ("exception", "timeout"),
])
def test_behavior_records_witnessed_duration_from_live_wait(tmp_path, native_outcome, cutoff_kind):
    recording = tmp_path / "behavior.sqlite"

    def record_bounds(execution, cutoff):
        execution.measure_censored(
            "integer", 2**53 + 1, value_type="int", namespace="worker", version=2, unit="as",
            inclusive=True, reason="unfinished at deadline", cutoff=cutoff,
        )
        execution.measure_censored(
            "real", 0.004, value_type="real", namespace="worker", version=2, unit="s", scale="interval",
            inclusive=False, reason="unfinished at deadline", cutoff=cutoff,
        )
        execution.measure_censored(
            "decimal", Decimal("0.004000000000000001"), value_type="decimal", namespace="worker",
            version=2, unit="s", inclusive=False, reason="unfinished at deadline", cutoff=cutoff,
        )

    with _blocked_local_task() as (future, completed), BehaviorRecorder(recording) as recorder:
        with recorder.scenario("work") as execution:
            execution_id = execution.execution_id
            if native_outcome == "returned":
                with execution.wait("result") as cutoff:
                    started = monotonic_ns()
                    assert completed.wait(0.02) is False
                    waited = monotonic_ns() - started
                    assert future.running() and not future.done()
                    cutoff.cutoff(cutoff_kind, unfinished=True)
                record_bounds(execution, cutoff)
            else:
                with pytest.raises(TimeoutError) as raised:
                    with execution.wait("result") as cutoff:
                        started = monotonic_ns()
                        try:
                            future.result(timeout=0.02)
                        except TimeoutError as error:
                            native_error = error
                            waited = monotonic_ns() - started
                            assert future.running() and not future.done()
                            cutoff.cutoff(cutoff_kind, unfinished=True)
                            record_bounds(execution, cutoff)
                            raise
                assert raised.value is native_error
            execution.measure("healthy-neighbor", False, value_type="bool")
        with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as live:
            (run_id,) = live.execute("SELECT run_id FROM runs").fetchone()

    clean = tmp_path / "main-only"
    clean.mkdir()
    copy = clean / recording.name
    shutil.copyfile(recording, copy)
    assert list(clean.iterdir()) == [copy]
    assert not any(tmp_path.glob("behavior.sqlite-*"))
    assert inspect.runs(copy)["error"]["code"] == "incompatible_profile"
    with closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)) as reader:
        assert reader.execute("PRAGMA application_id").fetchone() == (0x46524248,)
        assert reader.execute("PRAGMA user_version").fetchone() == (7,)
        assert reader.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert reader.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        assert reader.execute("SELECT run_id, close_state FROM runs").fetchall() == [(run_id, "clean")]
        assert reader.execute("SELECT run_id, execution_id FROM scenario_executions").fetchall() == [(run_id, execution_id)]

        (operation,) = reader.execute(
            "SELECT o.operation_id, o.status, o.native_outcome, o.exception_type, o.elapsed_ns, "
            "s.monotonic_ns, e.monotonic_ns, e.event_id, e.kind, e.family, e.source_id, "
            "e.witness_class, e.provenance, e.details_json "
            "FROM operations o JOIN events s ON (s.run_id, s.execution_id, s.event_id) = "
            "(o.run_id, o.execution_id, o.start_event_id) "
            "JOIN events e ON (e.run_id, e.execution_id, e.event_id) = (o.run_id, o.execution_id, o.end_event_id) "
            "WHERE o.run_id = ? AND o.execution_id = ?",
            (run_id, execution_id),
        ).fetchall()
        (operation_id, status, outcome, exception_type, elapsed, start_ns, cutoff_ns, event_id,
         kind, family, source, witness, provenance, details) = operation
        assert (status, outcome, exception_type) == (
            "timeout", native_outcome, "TimeoutError" if native_outcome == "exception" else None,
        )
        assert type(elapsed) is int and elapsed == cutoff_ns - start_ns >= waited > 0
        assert (kind, family, source, witness, provenance) == (
            f"function.{cutoff_kind}", "function", "application", "app_reported", "observed",
        )
        details = json.loads(details)
        assert details["operation_id"] == operation_id and details["name"] == "result"
        assert details["unfinished"] is True

        rows = reader.execute(
            "SELECT d.metric_key, d.value_type, d.scale, d.unit, m.value_int, m.value_real, m.value_text, "
            "m.censor_lower_int, m.censor_lower_real, m.censor_lower_text, m.censor_inclusive, "
            "typeof(m.censor_lower_int), typeof(m.censor_lower_real), typeof(m.censor_lower_text) "
            "FROM measurements m JOIN metric_definitions d USING (definition_id) "
            "WHERE m.status = 'censored' ORDER BY d.metric_key"
        ).fetchall()
        assert rows == [
            ("decimal", "decimal", "ratio", "s", None, None, None, None, None, "0.004000000000000001",
             0, "null", "null", "text"),
            ("integer", "int", "ratio", "as", None, None, None, 9007199254740993, None, None,
             1, "integer", "null", "null"),
            ("real", "real", "interval", "s", None, None, None, None, 0.004, None,
             0, "null", "real", "null"),
        ]
        assert {row for row in reader.execute(
            "SELECT m.run_id, m.execution_id, m.subject_id, d.namespace, d.metric_version, d.is_duration, "
            "m.is_duration, m.reason, m.witness_event_id, m.censor_event_id, m.source_id, m.censor_source_id "
            "FROM measurements m JOIN metric_definitions d USING (definition_id) WHERE m.status = 'censored'"
        )} == {(run_id, execution_id, execution_id, "worker", 2, 1, 1, "unfinished at deadline",
                event_id, event_id, "application", "application")}
        assert reader.execute(
            "SELECT m.status, m.value_type, m.value_int, m.censor_event_id "
            "FROM measurements m JOIN metric_definitions d USING (definition_id) WHERE d.metric_key = 'healthy-neighbor'"
        ).fetchall() == [("present", "bool", 0, None)]
    assert list(clean.iterdir()) == [copy]


def test_behavior_rejects_invalid_censored_values_and_keeps_valid_neighbors(tmp_path):
    recording = tmp_path / "values.sqlite"
    with _blocked_local_task() as (future, completed), BehaviorRecorder(recording) as recorder:
        with recorder.scenario("bounds") as execution:
            with execution.wait("result") as cutoff:
                assert completed.wait(0.005) is False and future.running()
                cutoff.cutoff("timeout", unfinished=True)
            options = {"value_type": "int", "unit": "ns", "inclusive": True,
                       "reason": "waiting for worker", "cutoff": cutoff}
            for bound, override in (
                (-1, {}),
                (2**63, {}),
                (True, {}),
                ("1", {}),
                (1.0, {}),
                (1, {"value_type": "real"}),
                (-0.125, {"value_type": "real"}),
                (float("inf"), {"value_type": "real"}),
                (float("nan"), {"value_type": "real"}),
                (Decimal("-0.125"), {"value_type": "decimal"}),
                (Decimal("Infinity"), {"value_type": "decimal"}),
                (Decimal("NaN"), {"value_type": "decimal"}),
                (Decimal("1e1025"), {"value_type": "decimal"}),
                (Decimal("9" * 1025), {"value_type": "decimal"}),
                (1, {"inclusive": 1}),
                (1, {"inclusive": None}),
                (1, {"reason": ""}),
                (1, {"reason": None}),
                (1, {"scale": "ordinal"}),
                (1, {"scale": "count"}),
                (1, {"scale": "nominal"}),
                (1, {"value_type": "bool"}),
                ("label", {"value_type": "text"}),
            ):
                with pytest.raises(ValueError):
                    execution.measure_censored("rejected", bound, **(options | override))
            execution.measure_censored("valid-bound", 1, **options)
            with pytest.raises(ValueError):
                execution.measure_censored("valid-bound", 1, **(options | {"unit": "ms"}))
            execution.measure("valid-neighbor", 7, value_type="int")

    assert inspect.runs(recording)["error"]["code"] == "incompatible_profile"
    with closing(sqlite3.connect(recording)) as reader:
        assert reader.execute(
            "SELECT d.metric_key, d.unit, m.status, m.value_int, m.censor_lower_int "
            "FROM measurements m JOIN metric_definitions d USING (definition_id) ORDER BY d.metric_key"
        ).fetchall() == [("valid-bound", "ns", "censored", None, 1), ("valid-neighbor", "1", "present", 7, None)]
        assert reader.execute("SELECT count(*) FROM metric_definitions").fetchone() == (2,)


def test_behavior_requires_scoped_unfinished_cutoff_evidence(tmp_path):
    recording = tmp_path / "scope.sqlite"
    options = {"value_type": "int", "unit": "ns", "inclusive": True, "reason": "unfinished"}
    with _blocked_local_task() as (future, completed), BehaviorRecorder(recording) as recorder:
        with recorder.scenario("source") as source:
            with source.wait("native-result") as ordinary:
                with pytest.raises(ValueError):
                    ordinary.cutoff("cancelled", unfinished=True)
                with pytest.raises(ValueError):
                    ordinary.cutoff("deadline", unfinished=False)
                with pytest.raises(ValueError):
                    ordinary.cutoff("deadline", unfinished=None)
                with pytest.raises(ValueError):
                    ordinary.cutoff("deadline", unfinished=1)
                with pytest.raises(ValueError):
                    source.measure_censored("ordinary-event", 1, cutoff=ordinary, **options)
            with pytest.raises(ValueError):
                ordinary.cutoff("timeout", unfinished=True)
            with pytest.raises(ValueError):
                source.measure_censored("no-event", 1, **options)
            with pytest.raises(ValueError):
                source.measure_censored("unrelated-event", 1, cutoff="unrelated-event-id", **options)

            with source.wait("result") as witnessed:
                assert completed.wait(0.005) is False and future.running()
                witnessed.cutoff("timeout", unfinished=True)
                with pytest.raises(ValueError):
                    witnessed.cutoff("timeout", unfinished=True)
            with recorder.scenario("other") as other:
                with pytest.raises(ValueError):
                    other.measure_censored("foreign-event", 1, cutoff=witnessed, **options)
                other.measure("other-neighbor", None, value_type="null")
            source.measure_censored("valid-bound", 1, cutoff=witnessed, **options)

    assert inspect.runs(recording)["error"]["code"] == "incompatible_profile"
    with closing(sqlite3.connect(recording)) as reader:
        assert reader.execute(
            "SELECT d.metric_key, m.status FROM measurements m JOIN metric_definitions d USING (definition_id) "
            "ORDER BY d.metric_key"
        ).fetchall() == [("other-neighbor", "present"), ("valid-bound", "censored")]
        assert reader.execute("SELECT kind FROM events WHERE kind IN ('function.timeout', 'function.deadline')").fetchall() == [
            ("function.timeout",),
        ]


@pytest.fixture(scope="module")
def witnessed_behavior_source(tmp_path_factory):
    path = tmp_path_factory.mktemp("witnessed-source") / "healthy.sqlite"
    with _blocked_local_task() as (future, completed), BehaviorRecorder(path) as recorder:
        with recorder.scenario("work") as execution:
            with execution.wait("result") as cutoff:
                assert completed.wait(0.005) is False and future.running()
                cutoff.cutoff("timeout", unfinished=True)
            execution.measure_censored("duration", 1, value_type="int", unit="ns", inclusive=True,
                                       reason="unfinished", cutoff=cutoff)
    return path


@pytest.mark.parametrize(("mutation", "checks_ok"), [
    pytest.param("UPDATE measurements SET censor_inclusive = 2", False, id="invalid-inclusivity"),
    pytest.param("UPDATE metric_definitions SET unit = 'ms'", True, id="stale-definition-digest"),
    pytest.param("UPDATE events SET details_json = json_set(details_json, '$.unfinished', json('false')) "
                 "WHERE kind = 'function.timeout'", True, id="work-observed-finished"),
    pytest.param("UPDATE events SET details_json = json_remove(details_json, '$.unfinished') "
                 "WHERE kind = 'function.timeout'", True, id="unknown-progress"),
    pytest.param("UPDATE measurements SET value_int = 0", False, id="unexpected-exact-value"),
    pytest.param("UPDATE operations SET elapsed_ns = elapsed_ns + 1", True, id="elapsed-mismatch"),
])
def test_external_behavior_refuses_malformed_witnessed_duration(tmp_path, witnessed_behavior_source, mutation, checks_ok):
    assert inspect.runs(witnessed_behavior_source)["error"]["code"] == "incompatible_profile"
    damaged = tmp_path / "damaged.sqlite"
    shutil.copyfile(witnessed_behavior_source, damaged)
    with closing(sqlite3.connect(damaged)) as editor:
        if not checks_ok:
            editor.execute("PRAGMA ignore_check_constraints = ON")
        assert editor.execute(mutation).rowcount == 1
        editor.commit()
        editor.execute("PRAGMA ignore_check_constraints = OFF")
        assert (editor.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)) is checks_ok
        assert editor.execute("PRAGMA foreign_key_check").fetchall() == []

    original = damaged.read_bytes()
    result = inspect.runs(damaged)
    assert not result["ok"] and result["scope"] == {} and result["data"] is None
    assert result["error"]["code"] == "recording_unreadable"
    assert damaged.read_bytes() == original
    assert list(tmp_path.iterdir()) == [damaged]


@pytest.mark.parametrize("exact_first", [True, False], ids=["exact-first", "censored-first"])
@pytest.mark.parametrize(("value_type", "unit", "exact", "bound", "exact_columns", "bound_columns"), [
    pytest.param("int", "as", 2**53 + 3, 2**53 + 1, (2**53 + 3, None, None),
                 (2**53 + 1, None, None), id="int"),
    pytest.param("real", "s", 0.0078125, 0.015625, (None, 0.0078125, None),
                 (None, 0.015625, None), id="real"),
    pytest.param("decimal", "s", Decimal("0.008000000000000001"), Decimal("0.015624999999999999"),
                 (None, None, "0.008000000000000001"), (None, None, "0.015624999999999999"), id="decimal"),
])
def test_duration_statuses_share_one_typed_definition(
    tmp_path, exact_first, value_type, unit, exact, bound, exact_columns, bound_columns,
):
    recording = tmp_path / "duration.sqlite"
    definition = {"namespace": "worker", "version": 7, "value_type": value_type, "unit": unit, "scale": "ratio"}
    with _blocked_local_task() as (future, completed), BehaviorRecorder(recording) as recorder:
        if exact_first:
            with recorder.scenario("completed request") as execution:
                execution.measure("completion", exact, duration=True, **definition)
        with recorder.scenario("timed-out request") as execution:
            with execution.wait("pending request") as wait:
                assert completed.wait(0.015625) is False and future.running()
                wait.cutoff("timeout", unfinished=True)
                execution.measure_censored("completion", bound, inclusive=False, reason="worker still running",
                                           cutoff=wait, **definition)
        if not exact_first:
            with recorder.scenario("completed request") as execution:
                execution.measure("completion", exact, duration=True, **definition)
        with recorder.scenario("missing telemetry") as execution:
            execution.measure("completion", duration=True, status="missing", reason="telemetry unavailable",
                              **definition)
            with pytest.raises(ValueError):
                execution.measure("completion", exact, duration=True, **(definition | {"unit": "ms"}))
            execution.measure("ordinary", True, value_type="bool")

    portable = tmp_path / "portable"
    portable.mkdir()
    copy = portable / recording.name
    assert not any(tmp_path.glob("duration.sqlite-*"))
    shutil.copyfile(recording, copy)
    assert inspect.runs(copy)["error"]["code"] == "incompatible_profile"
    with closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)) as reader:
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        assert reader.execute(
            "SELECT namespace, metric_key, metric_version, value_type, scale, unit, is_duration "
            "FROM metric_definitions ORDER BY metric_key"
        ).fetchall() == [
            ("worker", "completion", 7, value_type, "ratio", unit, 1),
            ("app", "ordinary", 1, "bool", "nominal", "1", 0),
        ]
        rows = reader.execute(
            "SELECT m.status, m.value_type, m.is_duration, m.value_int, m.value_real, m.value_text, "
            "m.censor_lower_int, m.censor_lower_real, m.censor_lower_text, m.censor_inclusive, m.reason "
            "FROM measurements m JOIN metric_definitions d USING (definition_id) "
            "WHERE d.metric_key = 'completion' ORDER BY m.rowid"
        ).fetchall()
        present = ("present", value_type, 1, *exact_columns, None, None, None, None, None)
        censored = ("censored", value_type, 1, None, None, None, *bound_columns, 0, "worker still running")
        missing = ("missing", value_type, 1, None, None, None, None, None, None, None, "telemetry unavailable")
        assert rows == ([present, censored, missing] if exact_first else [censored, present, missing])
        assert reader.execute(
            "SELECT count(DISTINCT m.definition_id), count(DISTINCT m.execution_id) FROM measurements m "
            "JOIN metric_definitions d USING (definition_id) WHERE d.metric_key = 'completion'"
        ).fetchone() == (1, 3)
        assert reader.execute(
            "SELECT m.status, m.is_duration, m.value_int FROM measurements m "
            "JOIN metric_definitions d USING (definition_id) WHERE d.metric_key = 'ordinary'"
        ).fetchall() == [("present", 0, 1)]
    assert list(portable.iterdir()) == [copy]


@pytest.mark.parametrize("native_outcome", ["returned", "exception"])
def test_live_cutoff_preserves_pending_outcome_in_retained_backup(tmp_path, native_outcome):
    recording = tmp_path / "live.sqlite"
    backup = tmp_path / "retained.sqlite"

    def observed_wait(path):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
            (wait,) = reader.execute(
                "SELECT o.status, o.native_outcome, o.exception_type, o.elapsed_ns, "
                "cutoff.monotonic_ns - started.monotonic_ns, m.status, m.censor_lower_real, m.value_real "
                "FROM measurements m JOIN operations o ON (o.run_id, o.execution_id, o.end_event_id) = "
                "(m.run_id, m.execution_id, m.censor_event_id) "
                "JOIN events cutoff ON (cutoff.run_id, cutoff.execution_id, cutoff.event_id) = "
                "(o.run_id, o.execution_id, o.end_event_id) "
                "JOIN events started ON (started.run_id, started.execution_id, started.event_id) = "
                "(o.run_id, o.execution_id, o.start_event_id)"
            ).fetchall()
            assert type(wait[3]) is int and wait[3] == wait[4] >= 15_625_000
            assert wait[5:] == ("censored", 0.015625, None)
            assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
            return wait

    with _blocked_local_task() as (future, completed), BehaviorRecorder(recording) as recorder:
        with recorder.scenario("request") as execution:
            def capture_pending(wait):
                assert future.running() and not future.done()
                wait.cutoff("timeout", unfinished=True)
                execution.measure_censored("completion", 0.015625, value_type="real", unit="s", inclusive=True,
                                           reason="worker still running", cutoff=wait)
                # Read and retain this committed view while the native wait outcome is still pending.
                assert inspect.runs(recording)["error"]["code"] == "incompatible_profile"
                pending = observed_wait(recording)
                assert pending[:3] == ("timeout", None, None)
                with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as live:
                    assert live.execute("PRAGMA journal_mode").fetchone() == ("wal",)
                    with closing(sqlite3.connect(backup)) as retained:
                        live.backup(retained)
                        assert retained.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
                        assert retained.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
                assert inspect.runs(backup)["error"]["code"] == "incompatible_profile"
                assert observed_wait(backup) == pending
                return pending, backup.read_bytes()

            if native_outcome == "returned":
                with execution.wait("bounded wait") as wait:
                    native_result = completed.wait(0.015625)
                    assert native_result is False
                    pending, retained_bytes = capture_pending(wait)
                assert native_result is False
            else:
                with pytest.raises(TimeoutError) as raised:
                    with execution.wait("bounded wait") as wait:
                        try:
                            future.result(timeout=0.015625)
                        except TimeoutError as error:
                            native_error = error
                            pending, retained_bytes = capture_pending(wait)
                            raise
                assert raised.value is native_error

            completed_wait = observed_wait(recording)
            assert completed_wait[:3] == (
                "timeout", native_outcome, "TimeoutError" if native_outcome == "exception" else None,
            )
            assert completed_wait[3:] == pending[3:]
            assert inspect.runs(recording)["error"]["code"] == "incompatible_profile"

    assert observed_wait(recording) == completed_wait
    assert observed_wait(backup) == pending
    assert backup.read_bytes() == retained_bytes
    assert inspect.runs(recording)["error"]["code"] == "incompatible_profile"
    assert inspect.runs(backup)["error"]["code"] == "incompatible_profile"

    damaged = tmp_path / "unrelated-cutoff.sqlite"
    shutil.copyfile(backup, damaged)
    with closing(sqlite3.connect(damaged)) as editor:
        assert editor.execute("UPDATE events SET kind = 'function.returned' WHERE kind = 'function.timeout'").rowcount == 1
        editor.commit()
        assert editor.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
        assert editor.execute("PRAGMA foreign_key_check").fetchall() == []
    malformed = damaged.read_bytes()
    result = inspect.runs(damaged)
    assert result["error"]["code"] == "recording_unreadable" and result["data"] is None
    assert damaged.read_bytes() == malformed


@pytest.mark.parametrize("measured", [True, False], ids=["measured", "unmeasured"])
def test_unfinished_native_wait_leaves_recording_incomplete(tmp_path, measured):
    recording = tmp_path / "abandoned-wait.sqlite"
    manual_wait = None
    try:
        with _blocked_local_task() as (future, completed), BehaviorRecorder(recording) as recorder:
            with recorder.scenario("request") as execution:
                wait_context = execution.wait("abandoned wait scope")
                wait = wait_context.__enter__()
                manual_wait = wait_context
                assert completed.wait(0.015625) is False and future.running()
                wait.cutoff("timeout", unfinished=True)
                if measured:
                    execution.measure_censored("completion", 0.015625, value_type="real", unit="s", inclusive=True,
                                               reason="worker still running", cutoff=wait)
            # The native outcome is still pending because the wait context was left open.
    finally:
        if manual_wait is not None:
            with pytest.raises(RuntimeError, match="inside its scenario context"):
                manual_wait.__exit__(None, None, None)

    assert not any(tmp_path.glob("abandoned-wait.sqlite-*"))
    assert inspect.runs(recording)["error"]["code"] == "incompatible_profile"
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as reader:
        assert reader.execute("SELECT close_state FROM runs").fetchall() == [("incomplete",)]
        (status, outcome, elapsed), = reader.execute("SELECT status, native_outcome, elapsed_ns FROM operations")
        assert (status, outcome) == ("timeout", None) and type(elapsed) is int and elapsed >= 15_625_000
        measurements = reader.execute("SELECT status, censor_lower_real FROM measurements").fetchall()
        assert measurements == ([("censored", 0.015625)] if measured else [])


@pytest.mark.parametrize("measured", [True, False], ids=["measured", "unmeasured"])
def test_cutoff_accepts_pending_backup_and_exception_without_retained_name(tmp_path, measured):
    recording = tmp_path / "cutoffs.sqlite"
    backup = tmp_path / "open-backup.sqlite"
    long_named_error = type("LongCutoffException" * 20, (RuntimeError,), {})
    original_error = long_named_error()
    duration = {"value_type": "real", "unit": "s"}

    with _blocked_local_task() as (future, completed), BehaviorRecorder(recording) as recorder:
        with recorder.scenario("two waits") as execution:
            with execution.wait("returned") as first:
                assert completed.wait(0.015625) is False and future.running()
                first.cutoff("deadline", unfinished=True)
            with pytest.raises(long_named_error) as raised:
                with execution.wait("raises") as second:
                    assert completed.wait(0.015625) is False and future.running()
                    second.cutoff("timeout", unfinished=True)
                    if measured:
                        execution.measure("duration", 0.0078125, duration=True, **duration)
                        execution.measure_censored("duration", 0.015625, inclusive=True, reason="still running",
                                                   cutoff=second, **duration)
                        execution.measure("duration", duration=True, status="missing", reason="not measured",
                                          **duration)
                    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as live:
                        with closing(sqlite3.connect(backup)) as retained:
                            live.backup(retained)
                            assert retained.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
                    raise original_error
            assert raised.value is original_error

    pending_elapsed = None
    for path, close_state, final_outcome in ((backup, "open", None), (recording, "clean", "exception")):
        assert inspect.runs(path)["error"]["code"] == "incompatible_profile"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
            assert reader.execute("SELECT close_state FROM runs").fetchall() == [(close_state,)]
            operations = reader.execute(
                "SELECT operations.status, native_outcome, exception_type, elapsed_ns, events.kind "
                "FROM operations JOIN events ON (events.run_id, events.execution_id, events.event_id) = "
                "(operations.run_id, operations.execution_id, operations.end_event_id) ORDER BY operations.rowid"
            ).fetchall()
            assert [row[:3] + row[4:] for row in operations] == [
                ("timeout", "returned", None, "function.deadline"),
                ("timeout", final_outcome, None, "function.timeout"),
            ]
            elapsed = tuple(row[3] for row in operations)
            assert all(type(value) is int and value >= 15_625_000 for value in elapsed)
            if pending_elapsed is None:
                pending_elapsed = elapsed
            assert elapsed == pending_elapsed
            measurements = reader.execute(
                "SELECT status, value_real, censor_lower_real, reason FROM measurements ORDER BY rowid"
            ).fetchall()
            assert measurements == ([
                ("present", 0.0078125, None, None), ("censored", None, 0.015625, "still running"),
                ("missing", None, None, "not measured"),
            ] if measured else [])
            assert reader.execute("SELECT count(*) FROM metric_definitions").fetchone() == (int(measured),)


@pytest.mark.parametrize("values", [(None, None), ("returned", "TimeoutError")],
                         ids=["pending-in-clean-run", "return-with-exception"])
def test_cutoff_refuses_inconsistent_native_outcome(tmp_path, witnessed_behavior_source, values):
    damaged = tmp_path / "invalid.sqlite"
    shutil.copyfile(witnessed_behavior_source, damaged)
    with closing(sqlite3.connect(damaged)) as editor:
        assert editor.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]
        assert editor.execute("UPDATE operations SET native_outcome=?, exception_type=?", values).rowcount == 1
        editor.commit()
        assert editor.execute("PRAGMA quick_check(1)").fetchall() == [("ok",)]
        assert editor.execute("PRAGMA foreign_key_check").fetchall() == []

    original = damaged.read_bytes()
    result = inspect.runs(damaged)
    assert not result["ok"] and result["data"] is None
    assert result["error"]["code"] == "recording_unreadable"
    assert damaged.read_bytes() == original


@pytest.fixture(scope="module")
def unmeasured_cutoff_endpoints(tmp_path_factory):
    recording = tmp_path_factory.mktemp("cutoff-endpoint-source") / "healthy.sqlite"
    with _blocked_local_task() as (future, completed), BehaviorRecorder(recording) as recorder:
        with recorder.scenario("two waits") as execution:
            with execution.operation("ordinary return"):
                pass
            for kind in ("deadline", "timeout"):
                with execution.wait(kind) as wait:
                    assert completed.wait(0.005) is False and future.running()
                    wait.cutoff(kind, unfinished=True)
    return recording


@pytest.mark.parametrize(("mutation", "changed"), [
    pytest.param("UPDATE operations SET status = 'returned' WHERE operation_id = :deadline_operation", 1,
                 id="cutoff-status-relabelled"),
    pytest.param("UPDATE events SET kind = 'function.returned' WHERE event_id = :deadline_event", 1,
                 id="timeout-with-ordinary-endpoint"),
    pytest.param("UPDATE events SET details_json = json_set(details_json, '$.operation_id', :timeout_operation) "
                 "WHERE event_id = :deadline_event", 1, id="cutoff-names-another-operation"),
    pytest.param("UPDATE events SET details_json = json_set(details_json, '$.operation_id', 'absent') "
                 "WHERE event_id = :deadline_event", 1, id="cutoff-names-absent-operation"),
    pytest.param("UPDATE events SET details_json = json_remove(details_json, '$.operation_id') "
                 "WHERE event_id = :deadline_event", 1, id="cutoff-missing-operation-id"),
    pytest.param("UPDATE operations SET end_event_id = CASE WHEN operation_id = :deadline_operation "
                 "THEN :timeout_event ELSE :deadline_event END "
                 "WHERE operation_id IN (:deadline_operation, :timeout_operation)", 2, id="swapped-cutoff-endpoints"),
    pytest.param("UPDATE operations SET status = 'timeout', end_event_id = :deadline_event, "
                 "ended_at = (SELECT observed_at FROM events WHERE event_id = :deadline_event), "
                 "elapsed_ns = (SELECT monotonic_ns FROM events WHERE event_id = :deadline_event) "
                 "- (SELECT monotonic_ns FROM events WHERE event_id = operations.start_event_id) "
                 "WHERE status = 'returned'", 1, id="borrowed-endpoint-with-owner-still-linked"),
])
def test_unmeasured_cutoff_refuses_inconsistent_endpoint(tmp_path, unmeasured_cutoff_endpoints, mutation, changed):
    assert inspect.runs(unmeasured_cutoff_endpoints)["error"]["code"] == "incompatible_profile"
    damaged = tmp_path / "damaged.sqlite"
    shutil.copyfile(unmeasured_cutoff_endpoints, damaged)
    with closing(sqlite3.connect(damaged)) as editor:
        assert editor.execute("SELECT count(*) FROM measurements").fetchone() == (0,)
        (deadline_op, deadline_event), (timeout_op, timeout_event) = editor.execute(
            "SELECT operation_id, end_event_id FROM operations WHERE status = 'timeout' ORDER BY rowid"
        ).fetchall()
        assert editor.execute(mutation, {
            "deadline_operation": deadline_op, "deadline_event": deadline_event,
            "timeout_operation": timeout_op, "timeout_event": timeout_event,
        }).rowcount == changed
        editor.commit()
        assert editor.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
        assert editor.execute("PRAGMA foreign_key_check").fetchall() == []

    original = damaged.read_bytes()
    result = inspect.runs(damaged)
    assert (result["ok"], result["data"], result["error"]["code"]) == (False, None, "recording_unreadable")
    assert damaged.read_bytes() == original


def test_cutoff_endpoint_check_preserves_ordinary_return_and_open_wait(tmp_path):
    recording = tmp_path / "ordinary-and-open.sqlite"
    with BehaviorRecorder(recording) as recorder:
        with recorder.scenario("ordinary and open") as execution:
            with execution.operation("ordinary return"):
                pass
            with execution.wait("before cutoff"):
                with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as reader:
                    assert reader.execute(
                        "SELECT status, end_event_id IS NULL FROM operations ORDER BY rowid"
                    ).fetchall() == [("returned", 0), ("running", 1)]
                assert inspect.runs(recording)["error"]["code"] == "incompatible_profile"
    assert inspect.runs(recording)["error"]["code"] == "incompatible_profile"


def test_record_explicit_relationships_and_read_main_file_copy(tmp_path):
    recording = tmp_path / "relationships.sqlite"
    copied_dir = tmp_path / "main-only"
    copied_dir.mkdir()
    copy = copied_dir / recording.name
    with BehaviorRecorder(recording) as recorder:
        with recorder.scenario("order flow") as execution:
            execution_id = execution.execution_id
            first = execution.business_event(
                "order.received", source_id="order-service", source_event_id="receipt-1", component="orders", version=2,
            )
            second = execution.business_event(
                "order.received", source_id="order-service", source_event_id="receipt-2", component="orders", version=2,
            )
            witness = execution.business_event(
                "payment.checked", source_id="payment-service", source_event_id="check-1", component="payments",
            )
            order = execution.record_object("order")
            payment = execution.record_object("payment")
            execution.link_event_object(first, order, qualifier="subject")
            execution.link_event_object(first, payment, qualifier="payment attempt")
            execution.link_event_object(second, order, qualifier="shared subject")
            execution.relate_objects(payment, order, witness=witness, relation="pays for", qualifier="authorised")
            execution.link_events(first, second, witness=witness, relation="parent", qualifier="order flow")
            execution.link_events(second, first, witness=witness, relation="retry", qualifier="second attempt")
            execution.link_events(first, second, witness=witness, relation="message", qualifier="order notice")
            execution.link_events(second, first, witness=witness, relation="causal", qualifier="explicit cause")
            execution.state(order, first, phase="before", projection="order totals")
            execution.state(order, second, phase="after", projection="order totals")

    assert not list(tmp_path.glob("relationships.sqlite-*"))
    shutil.copyfile(recording, copy)
    assert list(copied_dir.iterdir()) == [copy]
    with closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)) as connection:
        assert connection.execute("PRAGMA application_id").fetchone() == (0x46524248,)
        assert connection.execute("PRAGMA user_version").fetchone() == (7,)
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        run_id, close_state = connection.execute("SELECT run_id, close_state FROM runs").fetchone()
        assert close_state == "clean"
        scope = (run_id, execution_id)
        assert connection.execute(
            "SELECT run_id, execution_id, event_id, family, kind, event_version, source_id, source_event_id, "
            "component, witness_class FROM events ORDER BY source_id, source_event_id"
        ).fetchall() == [
            (*scope, first.event_id, "business", "order.received", 2, "order-service", "receipt-1", "orders", "app_reported"),
            (*scope, second.event_id, "business", "order.received", 2, "order-service", "receipt-2", "orders", "app_reported"),
            (*scope, witness.event_id, "business", "payment.checked", 1, "payment-service", "check-1", "payments",
             "app_reported"),
        ]
        assert first.event_id != second.event_id
        assert connection.execute("SELECT run_id, object_id, object_type FROM objects ORDER BY object_type").fetchall() == [
            (run_id, order.object_id, "order"), (run_id, payment.object_id, "payment"),
        ]
        assert connection.execute(
            "SELECT run_id, execution_id, event_id, object_id, qualifier FROM event_objects ORDER BY qualifier"
        ).fetchall() == [
            (*scope, first.event_id, payment.object_id, "payment attempt"),
            (*scope, second.event_id, order.object_id, "shared subject"),
            (*scope, first.event_id, order.object_id, "subject"),
        ]
        assert connection.execute(
            "SELECT run_id, execution_id, source_object_id, target_object_id, witness_event_id, relation, qualifier "
            "FROM object_relations"
        ).fetchall() == [(*scope, payment.object_id, order.object_id, witness.event_id, "pays for", "authorised")]
        assert connection.execute(
            "SELECT run_id, execution_id, source_event_id, target_event_id, witness_event_id, relation, qualifier "
            "FROM event_edges ORDER BY relation"
        ).fetchall() == [
            (*scope, second.event_id, first.event_id, witness.event_id, "causal", "explicit cause"),
            (*scope, first.event_id, second.event_id, witness.event_id, "message", "order notice"),
            (*scope, first.event_id, second.event_id, witness.event_id, "parent", "order flow"),
            (*scope, second.event_id, first.event_id, witness.event_id, "retry", "second attempt"),
        ]
        assert connection.execute(
            "SELECT run_id, execution_id, object_id, event_id, phase, projection, state_ref "
            "FROM object_states ORDER BY phase DESC"
        ).fetchall() == [
            (*scope, order.object_id, first.event_id, "before", "order totals", None),
            (*scope, order.object_id, second.event_id, "after", "order totals", None),
        ]


def test_relationship_submission_rejects_invalid_references_without_partial_writes(tmp_path):
    with BehaviorRecorder(tmp_path / "other.sqlite") as recorder:
        with recorder.scenario("other run") as execution:
            foreign_order = execution.record_object("order")

    recording = tmp_path / "relationships.sqlite"
    source = {"source_id": "order-service", "source_event_id": "receipt-1", "component": "orders"}
    with BehaviorRecorder(recording) as recorder:
        with recorder.scenario("first") as execution:
            first_id = execution.execution_id
            order = execution.record_object("order")
            first = execution.business_event("order.received", **source)
            replay = execution.business_event("order.received", **source)
            assert replay.event_id == first.event_id
            with pytest.raises(ValueError):
                execution.business_event("order.cancelled", **source)
            for kind in ("function.timeout", "function.deadline"):
                with pytest.raises(ValueError, match="reserved"):
                    execution.business_event(kind, **{**source, "source_event_id": "not-a-cutoff"})
            execution.link_event_object(first, order, qualifier="subject")
            execution.link_event_object(replay, order, qualifier="subject")

        with recorder.scenario("second") as execution:
            second_id = execution.execution_id
            second = execution.business_event("order.received", **source)
            with pytest.raises(ValueError):
                execution.link_event_object(first, order, qualifier="wrong execution")
            with pytest.raises(ValueError):
                execution.link_event_object(second, foreign_order, qualifier="wrong run")
            execution.link_event_object(second, order, qualifier="same run")

    assert inspect.runs(recording)["error"]["code"] == "incompatible_profile"
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT close_state FROM runs").fetchone() == ("clean",)
        assert connection.execute("SELECT object_id, object_type FROM objects").fetchall() == [(order.object_id, "order")]
        assert connection.execute(
            "SELECT execution_id, event_id, kind, source_event_id FROM events ORDER BY rowid"
        ).fetchall() == [
            (first_id, first.event_id, "order.received", "receipt-1"),
            (second_id, second.event_id, "order.received", "receipt-1"),
        ]
        assert first.event_id != second.event_id
        assert connection.execute(
            "SELECT execution_id, event_id, object_id, qualifier FROM event_objects ORDER BY rowid"
        ).fetchall() == [
            (first_id, first.event_id, order.object_id, "subject"),
            (second_id, second.event_id, order.object_id, "same run"),
        ]


def _stage1_vocabulary_bytes():
    from importlib.resources import files

    return files("evidattice").joinpath("stage1_vocabulary.json").read_bytes()


def test_stage1_vocabulary_resource_is_frozen():
    resource = _stage1_vocabulary_bytes()
    assert sha256(resource).hexdigest() == "476691679a9a22f4e87689849c26220c1298480118b5871e8d77a1cdb6ea41d4"
    vocabulary = json.loads(resource)
    assert type(vocabulary["schema_version"]) is int and vocabulary["schema_version"] == vocabulary["stage"] == 1
    assert set(vocabulary["source_families"]) == {"events", "operations", "measurements", "object_states"}
    assert vocabulary["scope"]["grain"] == ["execution", "canonical_object"]
    assert vocabulary["definitions"]["identity"] == ["namespace", "metric_key", "metric_version"]
    assert set(vocabulary["aggregates"]) == {
        "count", "distinct_count", "sum", "min", "max", "value", "state", "first", "last",
    }
    assert vocabulary["filters"]["truth"] == ["T", "F", "U"]


def test_stage1_selectors_recover_committed_counts_and_four_families(tmp_path):
    ledger = tmp_path / "ledger.sqlite"
    recording = tmp_path / "behavior.sqlite"
    count_statement = "SELECT count(*) FROM ledger"
    expected = {}
    with closing(sqlite3.connect(ledger, isolation_level=None)) as writer:
        writer.execute("CREATE TABLE ledger (marker INTEGER PRIMARY KEY)")
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as reader, \
                BehaviorRecorder(recording) as recorder:
            for committed_count in (0, 2):
                with recorder.scenario("read committed ledger") as execution:
                    with execution.operation("ledger count"):
                        writer.execute("BEGIN")
                        writer.executemany("INSERT INTO ledger VALUES (?)", ((n,) for n in range(committed_count)))
                        writer.execute("COMMIT")
                        writer.execute("BEGIN")
                        writer.execute("INSERT INTO ledger VALUES (-1)")
                        assert writer.execute(count_statement).fetchone() == (committed_count + 1,)
                        assert reader.execute(count_statement).fetchone() == (committed_count,)
                        writer.execute("ROLLBACK")
                        observed_count, = reader.execute(count_statement).fetchone()
                    assert observed_count == committed_count
                    execution.measure("committed-rows", observed_count, namespace="ledger", value_type="int",
                                      scale="count", unit="row")
                    event = execution.business_event(
                        "ledger.counted", source_id="ledger-observer",
                        source_event_id=f"read-{committed_count}", component="ledger",
                    )
                    item = execution.record_object("ledger")
                    execution.state(item, event, phase="after", projection="row-count")
                    expected[execution.execution_id] = committed_count, event.event_id, item.object_id

    assert not list(tmp_path.glob("behavior.sqlite-*"))
    vocabulary = json.loads(_stage1_vocabulary_bytes())
    count_column = vocabulary["typed_storage"]["value"]["int"]
    assert count_column == "value_int"
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as stored:
        run_id, close_state = stored.execute("SELECT run_id, close_state FROM runs").fetchone()
        assert close_state == "clean"
        definition, = stored.execute(
            "SELECT definition_id FROM metric_definitions WHERE namespace=? AND metric_key=? AND metric_version=? "
            "AND value_type=? AND scale=? AND unit=? AND grain=?",
            ("ledger", "committed-rows", 1, "int", "count", "row", "execution"),
        ).fetchone()

        def read_family(family, selectors, execution_id):
            assert set(selectors) <= vocabulary["source_families"][family].keys()
            columns = ", ".join(count_column if selector == "value" else selector for selector in selectors)
            return stored.execute(
                f"SELECT {columns} FROM {family} WHERE run_id=? AND execution_id=?", (run_id, execution_id),
            ).fetchall()

        for execution_id, (count, event_id, object_id) in expected.items():
            measurement, = read_family(
                "measurements",
                ("definition_id", "subject_id", "grain", "value_type", "status", "value", "origin",
                 "source_id", "witness_event_id"),
                execution_id,
            )
            assert measurement[:7] == (definition, execution_id, "execution", "int", "present", count, "declared")
            assert type(measurement[5]) is int
            events = {event[0]: event[1:] for event in read_family(
                "events", ("event_id", "family", "kind", "source_id", "witness_class"), execution_id,
            )}
            assert events[event_id] == ("business", "ledger.counted", "ledger-observer", "app_reported")
            assert events[measurement[8]] == ("measurement", "measurement.recorded", measurement[7], "app_reported")

            operation, = read_family(
                "operations", ("kind", "status", "native_outcome", "start_event_id", "end_event_id"), execution_id,
            )
            assert operation[:3] == ("function", "returned", "returned")
            assert events[operation[3]][:2] == ("function", "function.start")
            assert events[operation[4]][:2] == ("function", "function.returned")
            assert read_family(
                "object_states", ("object_id", "event_id", "phase", "projection", "state_ref"), execution_id,
            ) == [(object_id, event_id, "after", "row-count", None)]


def test_metric_admissibility_comparison_context():
    from dataclasses import replace

    from evidattice._metric_admissibility import (
        ApprovedUnitConversion, HistoricalCompatibility, MetricDefinition, MetricOperand, metric_admissible,
    )

    provider = MetricDefinition(
        namespace="provider", metric_key="effects", metric_version=1, value_type="int",
        scale="count", unit="1", dimension="occurrences", grain="execution",
        cardinality="occurrences", population="settled-effects", source="provider-receipt",
        witness="boundary", retention="count-only",
    )
    left = MetricOperand(provider, 2)
    later = replace(provider, metric_version=2)
    later_operand = MetricOperand(later, 3)
    assert not metric_admissible("historical", "equality", left, later_operand)

    assert metric_admissible("historical", "equality", left, MetricOperand(provider, 3))
    compatibility = HistoricalCompatibility("provider", "effects", (1, 2))
    assert metric_admissible("historical", "equality", left, later_operand, compatibility=compatibility)
    assert metric_admissible("historical", "equality", later_operand, left, compatibility=compatibility)
    assert not metric_admissible("historical", "equality", left, later_operand,
                                 conversion=ApprovedUnitConversion("1", "1", "occurrences"))
    for unrelated in (
        replace(compatibility, namespace="app"),
        replace(compatibility, metric_key="refunds"),
        replace(compatibility, versions=(1, 3)),
        replace(compatibility, versions=(True, 2)),
        replace(compatibility, versions=(Decimal("sNaN"), 2)),
    ):
        assert not metric_admissible("historical", "equality", left, later_operand, compatibility=unrelated)
    for incompatible in (
        replace(later, metric_key="refunds"),
        replace(later, namespace="app"),
        replace(later, cardinality="distinct"),
        replace(later, population="all-effects"),
        replace(later, witness="app-reported"),
        replace(later, retention="different-policy"),
        replace(later, aggregation="additive"),
    ):
        assert not metric_admissible("historical", "equality", left, MetricOperand(incompatible, 2),
                                     compatibility=compatibility)

    ledger = replace(provider, namespace="app", metric_key="resulting-rows",
                     population="committed-ledger", source="ledger-readback", witness="app-reported")
    right = MetricOperand(ledger, 2)
    applicable = {"target_grain": "execution", "applicable": True}
    assert metric_admissible("cross_metric", "equality", left, right, **applicable)
    assert not metric_admissible("historical", "equality", left, right)
    assert not metric_admissible("cross_metric", "equality", left, right, target_grain="execution")
    assert not metric_admissible("cross_metric", "equality", left, right, applicable=True)
    assert not metric_admissible("cross_metric", "equality", left, right, target_grain="canonical_object", applicable=True)
    for incompatible in (
        MetricOperand(replace(ledger, grain="canonical_object"), 2),
        MetricOperand(replace(ledger, dimension="currency"), 2),
        MetricOperand(replace(ledger, scale="ratio"), 2),
        MetricOperand(replace(ledger, value_type="bool", scale="nominal"), True),
    ):
        assert not metric_admissible("cross_metric", "equality", left, incompatible, **applicable)

    milliseconds = replace(provider, metric_key="elapsed", scale="ratio", dimension="time",
                           unit="ms", is_duration=True)
    seconds = replace(milliseconds, metric_version=2, unit="s")
    minute_def = replace(seconds, unit="min")
    duration = MetricOperand(milliseconds, 2_000)
    original = MetricOperand(seconds, 2)
    convert_seconds = ApprovedUnitConversion(source_unit="s", target_unit="ms", dimension="time")
    convert_minutes = ApprovedUnitConversion(source_unit="min", target_unit="ms", dimension="time")
    wrong_dimension = ApprovedUnitConversion(source_unit="s", target_unit="ms", dimension="money")
    assert metric_admissible("historical", "difference", duration, original, conversion=convert_seconds)
    assert metric_admissible("cross_metric", "ordering", duration, original, conversion=convert_seconds, **applicable)
    assert not metric_admissible("historical", "difference", duration, original)
    assert not metric_admissible("historical", "difference", duration, original, conversion=convert_minutes)
    assert not metric_admissible("historical", "difference", duration, original, conversion=wrong_dimension)
    assert not metric_admissible("historical", "difference", original, duration, conversion=convert_seconds)
    conflicting_version = MetricOperand(replace(seconds, metric_version=milliseconds.metric_version), 2)
    assert not metric_admissible("historical", "difference", duration, conflicting_version,
                                 conversion=convert_seconds)
    assert not metric_admissible("cross_metric", "equality", duration, conflicting_version,
                                 conversion=convert_seconds, **applicable)
    assert not metric_admissible("historical", "difference", duration, MetricOperand(minute_def, 1),
                                 conversion=convert_seconds)
    assert not metric_admissible("historical", "difference", duration,
                                 MetricOperand(replace(seconds, population="other-barrier"), 2),
                                 conversion=convert_seconds)

    status = replace(ledger, metric_key="result-status", value_type="text", scale="nominal", dimension="category")
    status_value = MetricOperand(status, "settled")
    predicates = {"right_operation": "membership", "rows_aligned": True}
    assert metric_admissible("conditional", "ordering", duration, status_value, **predicates)
    assert not metric_admissible("conditional", "ordering", duration, status_value, right_operation="membership")
    assert not metric_admissible("conditional", "ordering", duration, status_value,
                                 right_operation="ordering", rows_aligned=True)
    assert not metric_admissible("conditional", "ordering", duration, status_value, rows_aligned=True)
    assert not metric_admissible("conditional", "ordering", duration, status_value,
                                 right_operation="distinct_count", rows_aligned=True)
    assert not metric_admissible("conditional", "ordering", duration,
                                 MetricOperand(replace(status, grain="canonical_object"), "settled"), **predicates)


def test_metric_admissibility_scale_operations():
    from dataclasses import replace

    from evidattice._metric_admissibility import MetricDefinition, MetricOperand, metric_admissible

    nominal = MetricDefinition(
        namespace="app", metric_key="recorded", metric_version=1, value_type="bool",
        scale="nominal", unit="1", dimension="category", grain="execution",
        cardinality="occurrences", population="committed", source="recorder",
        witness="app-reported", retention="typed-value",
    )

    def admit(operation, definition, a, b, **context):
        return metric_admissible("historical", operation, MetricOperand(definition, a),
                                 MetricOperand(definition, b), **context)

    assert admit("equality", nominal, True, False)
    assert admit("membership", nominal, True, False)
    assert admit("distinct_count", nominal, True, False)
    assert admit("frequency", nominal, True, False)
    assert admit("change", nominal, True, False)
    for operation in ("ordering", "difference", "sum", "ratio", "average"):
        assert not admit(operation, nominal, True, False)
    assert not admit("equality", nominal, True, 0)
    assert not admit("ordering", replace(nominal, value_type="int"), 1, 2)

    ordinal = replace(nominal, value_type="text", scale="ordinal", ordinal_order=("low", "medium", "high"))
    for operation in ("equality", "ordering", "rank", "quantile"):
        assert admit(operation, ordinal, "low", "high")
    for operation in ("difference", "sum", "ratio", "average"):
        assert not admit(operation, ordinal, "low", "high")
    assert not admit("ordering", replace(ordinal, ordinal_order=()), "low", "high")
    assert not admit("ordering", ordinal, "unranked", "high")

    interval = replace(nominal, value_type="decimal", scale="interval", unit="points", dimension="score")
    for operation in ("ordering", "difference"):
        assert admit(operation, interval, Decimal("9.25"), Decimal("10.00"))
    for operation in ("sum", "ratio"):
        assert not admit(operation, interval, Decimal("9.25"), Decimal("10.00"))
    assert not admit("difference", interval, Decimal("NaN"), Decimal("10.00"))

    ratio = replace(interval, scale="ratio", unit="kg", dimension="mass")
    assert admit("ratio", ratio, Decimal("0"), Decimal("2.5"))
    assert not admit("ratio", ratio, Decimal("2.5"), Decimal("-0"))
    assert not admit("sum", ratio, Decimal("2.5"), Decimal("5"))
    assert admit("sum", replace(ratio, aggregation="additive"), Decimal("2.5"), Decimal("5"))

    count = replace(nominal, value_type="int", scale="count", dimension="occurrences")
    assert admit("sum", count, 2**63, 4, disjoint=True)
    assert admit("sum", replace(count, cardinality="distinct"), 2, 4, disjoint=True)
    assert not admit("sum", count, 2, 4)
    assert admit("difference", count, 2, 4)
    assert admit("ratio", count, 0, 4)
    assert not admit("ratio", count, 4, 0)
    assert not admit("difference", count, -1, 4)
    assert not admit("ratio", count, 4, True)

    observed = MetricOperand(count, 4)
    for status in ("missing", "redacted", "truncated", "invalid", "not_collected", "not_applicable"):
        unavailable = MetricOperand(count, None, status=status)
        assert not metric_admissible("historical", "ratio", observed, unavailable)
        assert not metric_admissible("historical", "difference", unavailable, observed)
        assert metric_admissible("historical", "presence", observed, unavailable)
    duration = replace(ratio, dimension="time", unit="ms", is_duration=True)
    exact_duration = MetricOperand(duration, Decimal("20.5"))
    censored_duration = MetricOperand(duration, None, status="censored")
    assert not metric_admissible("historical", "ratio", exact_duration, censored_duration)
    assert not metric_admissible("historical", "difference", censored_duration, exact_duration)
    assert metric_admissible("historical", "presence", exact_duration, censored_duration)
    assert not metric_admissible("historical", "presence", observed, MetricOperand(count, None, status="censored"))
    assert not admit("difference", count, None, 4)
    null = replace(nominal, value_type="null")
    assert admit("is_null", null, None, None)
    assert not admit("equality", null, None, None)
    assert admit("equality", replace(null, null_category=True), None, None)


def test_metric_admissibility_requires_tolerance_for_real_equality():
    from dataclasses import replace

    from evidattice._metric_admissibility import MetricDefinition, MetricOperand, metric_admissible

    real = MetricDefinition(
        namespace="app", metric_key="score", metric_version=1, value_type="real",
        scale="ratio", unit="points", dimension="score", grain="execution",
        cardinality="occurrences", population="committed", source="recorder",
        witness="app-reported", retention="typed-value",
    )
    left = MetricOperand(real, 0.1 + 0.2)
    right = MetricOperand(real, 0.3)
    assert not metric_admissible("historical", "equality", left, right)

    cross = MetricOperand(replace(real, metric_key="reported-score"), 0.3)
    exact = replace(real, metric_key="exact-score", value_type="decimal")
    decimal_left = MetricOperand(exact, Decimal("0.1") + Decimal("0.2"))
    decimal_right = MetricOperand(exact, Decimal("0.3"))
    applicable = {"target_grain": "execution", "applicable": True}
    aligned = {"rows_aligned": True, "right_operation": "equality"}

    assert not metric_admissible("cross_metric", "equality", left, cross, **applicable)
    assert not metric_admissible("conditional", "equality", left, decimal_right, **aligned)
    assert not metric_admissible("conditional", "equality", decimal_left, right, **aligned)

    for invalid in (-0.01, float("inf"), -float("inf"), float("nan"), True, "0.01", Decimal("Infinity"), Decimal("NaN")):
        assert not metric_admissible("historical", "equality", left, right, tolerance=invalid)
        assert not metric_admissible("cross_metric", "equality", left, cross, tolerance=invalid, **applicable)
        assert not metric_admissible("conditional", "equality", left, decimal_right, tolerance=invalid, **aligned)
        assert not metric_admissible("conditional", "equality", decimal_left, right, right_tolerance=invalid, **aligned)

    for valid in (0, 0.01, Decimal("0.01")):
        assert metric_admissible("historical", "equality", left, right, tolerance=valid)
        assert metric_admissible("cross_metric", "equality", left, cross, tolerance=valid, **applicable)
        assert metric_admissible("conditional", "equality", left, decimal_right, tolerance=valid, **aligned)
        assert metric_admissible("conditional", "equality", decimal_left, right, right_tolerance=valid, **aligned)
        assert not metric_admissible("conditional", "equality", left, cross, tolerance=valid, **aligned)
        assert not metric_admissible("conditional", "equality", left, cross, right_tolerance=valid, **aligned)
        assert metric_admissible("conditional", "equality", left, cross, tolerance=valid, right_tolerance=valid, **aligned)

    missing_real = MetricOperand(real, None, status="missing")
    assert metric_admissible("historical", "equality", decimal_left, decimal_right)
    assert metric_admissible("historical", "presence", left, missing_real)
    assert not metric_admissible("historical", "equality", left, missing_real, tolerance=0.01)
    assert not metric_admissible("conditional", "equality", decimal_left, missing_real, right_tolerance=0.01, **aligned)
    assert not metric_admissible("historical", "equality", left, MetricOperand(real, float("inf")), tolerance=0.01)

    default_scale = replace(real, scale="nominal")
    default_left = MetricOperand(default_scale, left.value)
    default_right = MetricOperand(default_scale, right.value)
    assert not metric_admissible("historical", "equality", default_left, default_right)
    assert metric_admissible("historical", "equality", default_left, default_right, tolerance=0)
