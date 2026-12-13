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
            "null", "missing", "missing_measurement", None, None, None, "null", "null", "null",
        )
        assert measurement(2, "label")[:9] == (
            "text", "redacted", "redacted_measurement", None, None, None, "null", "null", "null",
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
        "missing": ("int", "missing", "missing_measurement", None, None, None),
        **{status: ("int", status, f"{status}_measurement", None, None, None) for status in
           ("redacted", "truncated", "invalid", "not_collected", "not_applicable")},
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
    pytest.param("measurements", "truncated", "reason = printf('%0257d', 0)", True, id="unavailable-long-reason"),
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
        )} == {(run_id, execution_id, execution_id, "worker", 2, 1, 1, "cutoff_observed",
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
        censored = ("censored", value_type, 1, None, None, None, *bound_columns, 0, "cutoff_observed")
        missing = ("missing", value_type, 1, None, None, None, None, None, None, None, "missing_measurement")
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
                ("present", 0.0078125, None, None), ("censored", None, 0.015625, "cutoff_observed"),
                ("missing", None, None, "missing_measurement"),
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


def test_coverage_event_fanout_preserves_scoped_occurrence_memberships(tmp_path):
    path = tmp_path / "fanout.sqlite"
    expected = {}
    with BehaviorRecorder(path) as recorder:
        for attempt in (1, 2):
            with recorder.scenario("business-fanout", conditions={"attempt": attempt}) as scenario:
                if attempt == 1:
                    shared = scenario.record_object("order")
                sibling = scenario.record_object("item")
                first = scenario.business_event("order.observed", source_id="local-ledger",
                                                source_event_id="occurrence-a", component="ledger")
                second = scenario.business_event("order.observed", source_id="local-ledger",
                                                 source_event_id="occurrence-b", component="ledger")
                scenario.link_event_object(first, shared, qualifier="order")
                scenario.link_event_object(first, sibling, qualifier="item")
                scenario.link_event_object(second, shared, qualifier="order")
                expected[scenario.execution_id] = {
                    "occurrence-a": (first.event_id, {(shared.object_id, "order"), (sibling.object_id, "item")}),
                    "occurrence-b": (second.event_id, {(shared.object_id, "order")}),
                }

    portable = tmp_path / "copied-fanout.sqlite"
    shutil.copyfile(path, portable)
    with closing(sqlite3.connect(portable.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        observed = {}
        for execution_id, source_event_id, event_id, object_id, qualifier in reader.execute(
            "SELECT e.execution_id, e.source_event_id, e.event_id, eo.object_id, eo.qualifier "
            "FROM events e JOIN event_objects eo USING (run_id, execution_id, event_id) "
            "WHERE e.source_id='local-ledger' AND e.kind='order.observed'"
        ):
            stored_event, links = observed.setdefault(execution_id, {}).setdefault(source_event_id, (event_id, set()))
            assert stored_event == event_id
            links.add((object_id, qualifier))
        assert observed == expected
        assert reader.execute(
            "SELECT execution_id, count(*) FROM events WHERE source_id='local-ledger' "
            "AND kind='order.observed' GROUP BY execution_id"
        ).fetchall() == sorted((execution_id, 2) for execution_id in expected)
        assert reader.execute("SELECT count(*) FROM event_objects").fetchone() == (6,)
        assert len({event_id for events in observed.values() for event_id, _ in events.values()}) == 4


def test_behavior_default_privacy_excludes_authorization_live_and_closed(tmp_path):
    canary = "fixture-authz-" + "5f42e73b9de36d98"
    secret = canary.encode()
    path = tmp_path / "private.sqlite"
    with BehaviorRecorder(path) as recorder:
        with recorder.scenario("private-conditions", conditions={
            "attempt": 3, "http": {"Authorization": canary},
        }):
            seen = [sidecar.name for sidecar in tmp_path.glob("private.sqlite*") if secret in sidecar.read_bytes()]
            assert (tmp_path / "private.sqlite-wal").is_file()
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
                live_conditions, = reader.execute("SELECT conditions_json FROM scenario_executions").fetchone()

    portable = tmp_path / "closed.sqlite"
    shutil.copyfile(path, portable)
    assert not (tmp_path / "private.sqlite-wal").exists()
    assert not seen, f"denied field survives live storage in {seen}"
    assert secret not in portable.read_bytes(), "denied field survives portable main file"
    assert canary not in live_conditions
    assert json.loads(live_conditions)["attempt"] == 3


def test_behavior_configured_producers_bind_source_scope_and_witness(tmp_path):
    from dataclasses import replace

    from evidattice.behavior import BehaviorObservation, BehaviorProducer

    sink = tmp_path / "authority-sink.sqlite"
    observed = []
    with closing(sqlite3.connect(sink)) as writer, writer:
        writer.execute("CREATE TABLE effects (occurrence TEXT PRIMARY KEY)")
        writer.execute("INSERT INTO effects VALUES ('committed-effect')")
    with closing(sqlite3.connect(sink)) as writer:
        writer.execute("INSERT INTO effects VALUES ('rolled-back-effect')")
        writer.rollback()

    def read_committed_effect():
        with closing(sqlite3.connect(sink.as_uri() + "?mode=ro", uri=True)) as reader:
            occurrence, = reader.execute("SELECT occurrence FROM effects").fetchone()
            assert reader.execute("SELECT count(*) FROM effects").fetchone() == (1,)
        observed.append(occurrence)
        return BehaviorObservation(occurrence)

    app = BehaviorProducer("fixture-app", "config-app", "business", "order.requested", "checkout")
    tests = BehaviorProducer("fixture-test", "config-test", "check", "verification.check", "checkout", mode="test")
    importer = BehaviorProducer("fixture-importer", "config-import", "messaging", "order.delivered",
                                "checkout", mode="import")
    declarer = BehaviorProducer("fixture-declaration", "config-declare", "business", "order.expected",
                                "checkout", mode="declare")
    observer = BehaviorProducer("fixture-observer", "config-sink", "db", "sink.committed",
                                "checkout", scenario_version="2", mode="observe", observer=read_committed_effect)
    recording = tmp_path / "source-authority.sqlite"
    with BehaviorRecorder(recording, producers=(app, tests, importer, declarer, observer)) as recorder:
        with recorder.scenario("checkout", version="2") as execution:
            report = execution.submit_event(app, source_event_id="request-a")
            test_report = execution.submit_event(tests, source_event_id="check-a")
            imported = execution.submit_event(importer, source_event_id="message-a")
            declared = execution.submit_event(declarer, source_event_id="expectation-a")
            witnessed = execution.observe_event(observer)
            execution.link_events(report, imported, witness=witnessed, relation="causal", qualifier="fixture")
            execution.measure("submitted-count", 1, value_type="int", scale="count")
            execution.measure("submitted-count", 2, value_type="int", scale="count")
            execution_id = execution.execution_id
            with pytest.raises(ValueError, match="not registered"):
                execution.observe_event(replace(observer))
            with pytest.raises(ValueError, match="configured observer"):
                execution.submit_event(observer, source_event_id="forged-observation")
            with pytest.raises(ValueError, match="does not authorize"):
                execution.observe_event(app)
            with pytest.raises(ValueError, match="configured producer"):
                execution.business_event("sink.committed", source_id="config-sink",
                                         source_event_id="forged-observation", component="behavior")
        with recorder.scenario("checkout", version="1") as other_version:
            with pytest.raises(ValueError, match="not authorized"):
                other_version.observe_event(observer)
        with recorder.scenario("billing", version="2") as other_scenario:
            with pytest.raises(ValueError, match="not authorized"):
                other_scenario.observe_event(observer)
    with BehaviorRecorder(tmp_path / "other-authority.sqlite") as other:
        with other.scenario("checkout", version="2") as execution:
            with pytest.raises(ValueError, match="not registered"):
                execution.observe_event(observer)

    assert observed == ["committed-effect"]
    assert not list(tmp_path.glob("source-authority.sqlite-*"))
    copy = tmp_path / "closed-authority.sqlite"
    shutil.copyfile(recording, copy)
    with closing(sqlite3.connect(copy.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        rows = reader.execute(
            "SELECT event_id, source_id, source_event_id, family, kind, provenance, witness_class "
            "FROM events WHERE execution_id=? AND family <> 'measurement'", (execution_id,),
        ).fetchall()
        assert set(rows) == {
            (report.event_id, "config-app", "request-a", "business", "order.requested", "declared", "app_reported"),
            (test_report.event_id, "config-test", "check-a", "check", "verification.check",
             "declared", "test_reported"),
            (imported.event_id, "config-import", "message-a", "messaging", "order.delivered",
             "imported", "external_import"),
            (declared.event_id, "config-declare", "expectation-a", "business", "order.expected",
             "declared", "declared"),
            (witnessed.event_id, "config-sink", "committed-effect", "db", "sink.committed",
             "observed", "boundary_adapter"),
        }
        assert reader.execute(
            "SELECT source_event_id, target_event_id, witness_event_id FROM event_edges WHERE execution_id=?",
            (execution_id,),
        ).fetchall() == [(report.event_id, imported.event_id, witnessed.event_id)]
        facts = reader.execute(
            "SELECT m.value_int, m.source_id, m.witness_event_id, e.source_event_id, e.witness_class, "
            "d.definition_hash, d.witness_json FROM measurements m "
            "JOIN metric_definitions d ON d.definition_id=m.definition_id "
            "JOIN events e ON (e.run_id,e.execution_id,e.event_id,e.source_id)="
            "(m.run_id,m.execution_id,m.witness_event_id,m.source_id) ORDER BY m.value_int"
        ).fetchall()
        assert [fact[0] for fact in facts] == [1, 2]
        assert all(fact[1] == "application" and fact[2] == fact[3] and fact[4] == "app_reported" for fact in facts)
        assert facts[0][2] != facts[1][2]
        policy_hash = facts[0][5]
        assert len(policy_hash) == 64 and all(character in "0123456789abcdef" for character in policy_hash)
        assert len({fact[5] for fact in facts}) == 1
        assert all(fact[2] not in fact[6] for fact in facts)
        for event_id, producer_id in (
            (report.event_id, "fixture-app"), (test_report.event_id, "fixture-test"),
            (imported.event_id, "fixture-importer"), (declared.event_id, "fixture-declaration"),
            (witnessed.event_id, "fixture-observer"),
        ):
            details, = reader.execute("SELECT details_json FROM events WHERE event_id=?", (event_id,)).fetchone()
            assert json.loads(details)["producer_id"] == producer_id


def test_capture_scoped_coverage(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from time import sleep

    start = datetime.now(timezone.utc) - timedelta(seconds=1)
    deadline = start + timedelta(seconds=2)
    basic = tmp_path / "declared.sqlite"
    with BehaviorRecorder(basic) as recorder:
        with recorder.scenario("settlement") as execution:
            proposed_population = {"account": "fixture"}
            write = execution._write

            @contextmanager
            def mutate_caller_data_during_write():
                proposed_population["authorization"] = "fixture-denied-after-validation"
                with write() as connection:
                    yield connection

            with monkeypatch.context() as setup:
                setup.setattr(execution, "_write", mutate_caller_data_during_write)
                missing = execution.declare_coverage(
                    source_id="undelivered", family="messaging", population=proposed_population,
                    predicate={"result": "paid"}, window_start=start, window_end=deadline,
                    terminal_barrier="drained", expected_inputs=["message"],
                )
            with closing(sqlite3.connect(basic)) as readback:
                assert readback.execute(
                    "SELECT status, expected_inputs_json, available_inputs_json, population_json "
                    "FROM coverage WHERE coverage_id=?",
                    (missing.coverage_id,),
                ).fetchall() == [("unknown", '["message"]', "[]", '{"account":"fixture"}')]
            manual = execution.business_event(
                "manual.claim", source_id="undelivered", source_event_id="claim", component="manual",
            )
            with pytest.raises(ValueError):
                execution.complete_coverage(missing, witness=manual)

    from evidattice.behavior import BehaviorObservation, BehaviorProducer

    sink = tmp_path / "fixture-receipts.sqlite"
    with closing(sqlite3.connect(sink)) as writer:
        writer.execute("CREATE TABLE receipts (receipt INTEGER PRIMARY KEY, population TEXT, slot TEXT, loss INT, sampled INT)")
        writer.commit()

        request = None
        def observe_receipt():
            population, scope, slot = request
            with closing(sqlite3.connect(sink.as_uri() + "?mode=ro", uri=True)) as reader:
                ordinal, loss, sampled = reader.execute(
                    "SELECT receipt, loss, sampled FROM receipts WHERE population=? AND slot IS ? "
                    "ORDER BY receipt DESC LIMIT 1", (population, slot),
                ).fetchone()
            return BehaviorObservation(
                f"receipt-{ordinal}", coverage=scope, input_id=slot, loss_count=loss, sampled=bool(sampled),
            )

        producer = BehaviorProducer(
            "local-sink-reader", "fixture-sink", "business", "fixture.receipt", "settlement",
            mode="observe", observer=observe_receipt,
        )
        recording = tmp_path / "covered.sqlite"
        start = datetime.now(timezone.utc)
        deadline = start + timedelta(seconds=2)
        with BehaviorRecorder(recording, producers=[producer]) as recorder:
            with recorder.scenario("settlement") as execution:
                scopes = {}
                expected_slots = {
                    "paid": ["row-a", "row-b"], "empty": [], "missing": ["message"],
                    "partial": ["row-p", "row-m"], "late": ["row-l"], "sampled": ["row-s"],
                    "lost": ["row-x"], "unclosed": ["row-u", "row-v"], "contested": [],
                }
                for population, slots in expected_slots.items():
                    scopes[population] = execution.declare_coverage(
                        source_id="undelivered" if population == "missing" else "fixture-sink",
                        family="messaging" if population == "missing" else "business",
                        population={"population": population},
                        predicate={"result": "paid"},
                        window_start=start, window_end=deadline,
                        terminal_barrier=f"{population}-sealed", expected_inputs=slots,
                    )

                def emit(population, slot=None, *, loss=0, sampled=False):
                    nonlocal request
                    writer.execute(
                        "INSERT INTO receipts (population, slot, loss, sampled) VALUES (?,?,?,?)",
                        (population, slot, loss or int(slot is None and population == "lost"),
                         int(sampled or (slot is None and population == "sampled"))),
                    )
                    writer.commit()
                    request = population, scopes[population], slot
                    return execution.observe_event(producer)

                for population, slot in (
                    ("paid", "row-a"), ("paid", "row-b"), ("partial", "row-p"),
                    ("sampled", "row-s"), ("lost", "row-x"), ("unclosed", "row-u"),
                ):
                    emit(population, slot)
                while (remaining := (deadline - datetime.now(timezone.utc)).total_seconds()) > 0:
                    sleep(remaining)
                emit("late", "row-l")

                witnesses = {
                    population: emit(population)
                    for population in ("paid", "empty", "partial", "late", "sampled", "lost")
                }
                emit("contested", loss=2, sampled=True)
                witnesses["contested"] = emit("contested")
                with pytest.raises(ValueError):
                    execution.complete_coverage(scopes["paid"], witness=witnesses["empty"])
                for population, witness in witnesses.items():
                    execution.complete_coverage(scopes[population], witness=witness)
                with pytest.raises(ValueError):
                    emit("paid", "post-closure")

    portable = tmp_path / "main-only.sqlite"
    shutil.copyfile(recording, portable)
    assert not list(tmp_path.glob("covered.sqlite-*"))
    with closing(sqlite3.connect(portable.as_uri() + "?mode=ro", uri=True)) as readback:
        assert readback.execute("PRAGMA foreign_key_check").fetchall() == []
        assert readback.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]
        scope_rows = readback.execute(
            "SELECT c.coverage_id,c.family,c.source_id,c.population_json,c.predicate_json,c.window_start,c.window_end,"
            "c.terminal_barrier,c.expected_inputs_json,c.available_inputs_json,c.status,c.reason,c.loss_count,"
            "c.sampling_json,c.completion_event_id,e.source_id,e.witness_class,e.details_json "
            "FROM coverage c LEFT JOIN events e ON (e.run_id,e.execution_id,e.event_id) = "
            "(c.run_id,c.execution_id,c.completion_event_id)",
        ).fetchall()
        assert len(scope_rows) == len(expected_slots)
        expected_status = {
            "paid": ("complete", None, ["row-a", "row-b"]),
            "empty": ("complete", None, []),
            "missing": ("unknown", "completion_not_observed", []),
            "partial": ("partial", "missing_inputs", ["row-p"]),
            "late": ("partial", "late_inputs", []),
            "sampled": ("partial", "sampled", ["row-s"]),
            "lost": ("partial", "lost_inputs", ["row-x"]),
            "unclosed": ("unknown", "completion_not_observed", ["row-u"]),
            "contested": ("partial", "conflicting_terminal_receipts", []),
        }
        for (coverage_id, family, source_id, population_json, predicate_json, window_start, window_end,
             barrier, expected, available, status, reason, loss, sampling, witness, witness_source,
             witness_class, witness_details) in scope_rows:
            population = json.loads(population_json)["population"]
            assert coverage_id == scopes[population].coverage_id
            assert (family, source_id) == (
                ("messaging", "undelivered") if population == "missing" else ("business", "fixture-sink")
            )
            assert json.loads(predicate_json) == {"result": "paid"}
            assert datetime.fromisoformat(window_start) == start
            assert datetime.fromisoformat(window_end) == deadline
            assert barrier == f"{population}-sealed"
            assert json.loads(expected) == expected_slots[population]
            assert (status, reason, json.loads(available)) == expected_status[population]
            assert loss == {"lost": 1, "contested": 2}.get(population, 0)
            assert json.loads(sampling).get("sampled", False) is (population in {"sampled", "contested"})
            if population not in witnesses:
                assert witness is witness_source is witness_class is witness_details is None
            else:
                assert witness == witnesses[population].event_id
                assert (witness_source, witness_class) == ("fixture-sink", "boundary_adapter")
                assert json.loads(witness_details)["coverage"] == {
                    "coverage_id": coverage_id, "input_id": None,
                    "loss_count": int(population == "lost"), "sampled": population == "sampled",
                }


def test_capture_tier_retention_per_field_and_native_outcomes(tmp_path):
    class NativeFailure(Exception):
        pass

    for tier in ("T0", "T1", "T2"):
        path = tmp_path / f"{tier}.sqlite"
        byte_control = {"k": "é" * 6}
        byte_control_json = json.dumps(byte_control, ensure_ascii=False, separators=(",", ":"))
        assert len(byte_control_json.encode()) == 20
        full_label = "λ" * 18
        options = {} if tier == "T0" else {
            "tier": tier,
            "allow_fields": ("state.ledger-summary", "check.actual", "check.expected", "source_metadata"),
            "allow_values": {"check.label": (full_label,)},
            "max_field_bytes": 20,
        }
        native_failure = NativeFailure("synthetic detail")
        with BehaviorRecorder(path, **options) as recorder:
            with recorder.scenario("field retention", conditions=byte_control) as execution:
                with execution.operation("count"):
                    result = sum([2, 3])
                assert result == 5
                with pytest.raises(NativeFailure) as raised:
                    with execution.operation("failure"):
                        raise native_failure
                assert raised.value is native_failure
                event = execution.business_event(
                    "ledger.counted", source_id="fixture", source_event_id="counted", component="ledger",
                    source_metadata=byte_control,
                )
                item = execution.record_object("ledger")
                execution.state(item, event, phase="after", projection="ledger-summary", value=False)
                execution.state(item, event, phase="after", projection="unlisted", value="no projection permission")
                execution.check("returned", outcome="pass", actual=None, expected=False, label=full_label)
                execution.check("availability", outcome="not_applicable", expected_status="not_applicable")
                original_in_live_files = any(
                    full_label.encode() in member.read_bytes() for member in tmp_path.glob(path.name + "*")
                )

        original_in_closed_file = full_label.encode() in path.read_bytes()
        assert not original_in_live_files and not original_in_closed_file, (
            f"unretained label bypassed {tier} in live storage or the closed recording"
        )
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("SELECT status, native_outcome FROM operations ORDER BY rowid").fetchall() == [
                ("returned", "returned"), ("exception", "exception"),
            ]
            assert db.execute(
                "SELECT native_outcome, conditions_json FROM scenario_executions",
            ).fetchall() == [("returned", byte_control_json)]
            stored_metadata, = db.execute(
                "SELECT json_extract(details_json,'$.metadata') FROM events WHERE kind='ledger.counted'"
            ).fetchone()
            assert stored_metadata == (None if tier == "T0" else byte_control_json)
            states = db.execute(
                "SELECT s.projection, a.body_text, a.omitted_reason FROM object_states AS s "
                "LEFT JOIN artifacts AS a ON (s.run_id,s.execution_id,s.state_ref)="
                "(a.run_id,a.execution_id,a.artifact_id) ORDER BY s.rowid",
            ).fetchall()
            assert states[0] == (
                ("ledger-summary", None, "tier_not_enabled")
                if tier == "T0" else ("ledger-summary", "false", None)
            )
            assert states[1] == (
                "unlisted", None, "tier_not_enabled" if tier == "T0" else "field_not_allowed",
            )
            checks = list(db.execute(
                "SELECT c.assertion_id, c.outcome, c.actual_ref, c.expected_ref, e.details_json "
                "FROM checks AS c JOIN events AS e ON (c.run_id,c.execution_id,c.event_id)="
                "(e.run_id,e.execution_id,e.event_id) ORDER BY c.rowid",
            ))
            assert [row[:2] for row in checks] == [("returned", "pass"), ("availability", "not_applicable")]

            def artifact(ref):
                return db.execute(
                    "SELECT body_text, stored_bytes, truncated, omitted_reason FROM artifacts WHERE artifact_id=?",
                    (ref,),
                ).fetchone()

            _, _, actual, expected, details = checks[0]
            label = artifact(json.loads(details)["label_ref"])
            if tier == "T2":
                assert artifact(actual) == ("null", 4, 0, None)
                assert artifact(expected) == ("false", 5, 0, None)
                assert label == (json.dumps("λ" * 9, ensure_ascii=False), 20, 1, None)
            else:
                assert artifact(actual) == artifact(expected) == label == (None, 0, 0, "tier_not_enabled")
            assert artifact(checks[1][2]) == (None, 0, 0, "missing")
            assert artifact(checks[1][3]) == (None, 0, 0, "not_applicable")


def test_capture_private_fields_discard_denied_data_before_storage(tmp_path, caplog, capsys):
    # Generated data only. The deny list also covers this opaque value outside authorization fields.
    denied = "synthetic-private-value-r15"
    authorization = "Bearer synthetic-default-auth-r15"
    denied_bytes = (denied.encode(), authorization.encode())
    fingerprints = tuple(sha256(value).hexdigest().encode() for value in denied_bytes)
    policy_ids = set()
    first_item = None
    for index in range(2):
        path = tmp_path / f"recording-{index}.sqlite"
        with BehaviorRecorder(
            path, tier="T2", allow_fields=("state", "check.actual", "check.expected", "source_metadata", "payload"),
            allow_values={"object.key": ("permitted-object",)},
            deny_values=(denied, f"unused-private-{index}"),
        ) as recorder:
            with recorder.scenario(
                "private fields",
                conditions={
                    "attempt": 1, "headers": {"AuThOrIzAtIoN": authorization, "source": "local"},
                    "denied": denied,
                },
            ) as execution:
                event = execution.business_event(
                    "ledger.counted", source_id="fixture", source_event_id="counted", component="ledger",
                    payload={"safe": "result", "api_key": denied},
                    source_metadata={"owner": "fixture", "authorization": authorization},
                )
                item = execution.record_object("ledger")
                if first_item is None:
                    first_item = item
                else:
                    with pytest.raises(ValueError, match="recording run"):
                        execution.correlate(first_item, event, namespace="fixture", key="permitted-object")
                assert execution.correlate(item, event, namespace="fixture", key="permitted-object") is not None
                assert execution.correlate(item, event, namespace="fixture", key=denied) is None
                execution.state(item, event, phase="after", projection="snapshot", value={"safe": 7, "password": denied})
                execution.check(
                    "field-control", outcome="pass",
                    actual={"authorized": False, "authorization": authorization},
                    expected=denied, label=f"omitted {denied}", reason=f"omitted {denied}",
                )
                execution.measure("optional", value_type="text", status="missing", reason=f"missing {denied}")
                execution.measure("private text", denied, value_type="text")
                private_type = type(denied, (RuntimeError,), {})
                native = private_type(authorization)
                with pytest.raises(RuntimeError) as preserved:
                    with execution.operation("native-private-error"):
                        raise native
                assert preserved.value is native
                with pytest.raises(ValueError) as rejected:
                    execution.link_event_object(event, item, qualifier=denied)
                assert denied not in str(rejected.value)
                with pytest.raises(ValueError) as invalid:
                    execution.check("invalid-field", outcome="pass", actual={"safe": object(), "password": denied})
                assert denied not in str(invalid.value)

                wal = path.with_name(path.name + "-wal")
                assert wal.exists()
                for live in tmp_path.glob(path.name + "*"):
                    assert all(forbidden not in live.read_bytes() for forbidden in (*denied_bytes, *fingerprints))

        portable = tmp_path / f"portable-{index}.sqlite"
        shutil.copyfile(path, portable)
        assert all(forbidden not in portable.read_bytes() for forbidden in (*denied_bytes, *fingerprints))
        with closing(sqlite3.connect(portable.as_uri() + "?mode=ro", uri=True)) as db:
            conditions = json.loads(db.execute("SELECT conditions_json FROM scenario_executions").fetchone()[0])
            assert conditions["attempt"] == 1
            assert conditions["headers"] == {"source": "local"}
            assert conditions["_retention"]["/headers/authorization"]["status"] == "redacted"
            assert db.execute("SELECT correlation_key FROM correlation_keys").fetchall() == [("permitted-object",)]
            bodies = db.execute("SELECT body_text, redacted FROM artifacts WHERE body_text IS NOT NULL").fetchall()
            assert {body: redacted for body, redacted in bodies} == {
                '{"authorized":false}': 1, '{"safe":7}': 1, '{"safe":"result"}': 1,
            }
            event_details = json.loads(db.execute(
                "SELECT details_json FROM events WHERE kind='ledger.counted'",
            ).fetchone()[0])
            assert event_details["metadata"] == {"owner": "fixture"}
            assert event_details["retention"]["/authorization"]["status"] == "redacted"
            assert event_details["payload_retention"]["/apikey"]["status"] == "redacted"
            assert event_details["object_key_retention"][0]["reason"] == "private_field"
            check = db.execute(
                "SELECT c.reason, actual.redacted, expected.omitted_reason, label.omitted_reason "
                "FROM checks AS c JOIN events AS e ON c.event_id=e.event_id "
                "JOIN artifacts AS actual ON c.actual_ref=actual.artifact_id "
                "JOIN artifacts AS expected ON c.expected_ref=expected.artifact_id "
                "JOIN artifacts AS label ON json_extract(e.details_json,'$.label_ref')=label.artifact_id",
            ).fetchall()
            assert check == [(None, 1, "private_field", "private_field")]
            assert db.execute("SELECT status, value_text, reason FROM measurements ORDER BY rowid").fetchall() == [
                ("missing", None, "missing_measurement"), ("redacted", None, "private_field"),
            ]
            assert db.execute("SELECT native_outcome, exception_type FROM operations").fetchall() == [("exception", None)]
            assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            policy_ids.add(json.loads(db.execute("SELECT policy_json FROM runs").fetchone()[0])["policy_id"])
    assert len(policy_ids) == 1  # Shared policy metadata is allowed. Denied originals are not its input.
    captured = capsys.readouterr()
    assert not any(
        forbidden.decode() in caplog.text + captured.err + captured.out
        for forbidden in (*denied_bytes, *fingerprints)
    )


def test_configured_recorder_admits_business_occurrences_only_via_producer(tmp_path):
    from evidattice.behavior import BehaviorProducer

    denied = "unlisted-fixture-source"
    recording = tmp_path / "configured.sqlite"
    grant = BehaviorProducer(
        "fixture-importer", "configured-feed", "business", "record.received", "source-admission",
        mode="import", component="fixture",
    )
    with BehaviorRecorder(recording, producers=(grant,)) as recorder:
        with recorder.scenario("source-admission") as execution:
            accepted = execution.submit_event(grant, source_event_id="configured-occurrence")
            with pytest.raises(ValueError, match="producer capability"):
                execution.business_event(
                    "record.received", source_id=denied, source_event_id="unlisted-occurrence",
                    component="fixture", payload={"marker": "unlisted-contribution"},
                )
            with pytest.raises(ValueError, match="producer capability"):
                execution.business_event(
                    "record.received", source_id=grant.source_id, source_event_id="borrowed-occurrence",
                    component="fixture",
                )

    portable = tmp_path / "configured-main-only.sqlite"
    shutil.copyfile(recording, portable)
    with closing(sqlite3.connect(portable.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        rows = db.execute(
            "SELECT event_id, source_id, source_event_id, provenance, witness_class, "
            "json_extract(details_json,'$.producer_id') FROM events"
        ).fetchall()
        assert rows == [
            (accepted.event_id, "configured-feed", "configured-occurrence", "imported",
             "external_import", "fixture-importer"),
        ]
        assert db.execute("SELECT count(*) FROM artifacts").fetchone() == (0,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []

    plain = tmp_path / "ordinary.sqlite"
    with BehaviorRecorder(plain) as recorder:
        with recorder.scenario("ordinary") as execution:
            execution.business_event(
                "record.received", source_id=denied, source_event_id="app-occurrence", component="fixture",
            )
    with closing(sqlite3.connect(plain.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("SELECT source_id, source_event_id, witness_class FROM events").fetchall() == [
            (denied, "app-occurrence", "app_reported"),
        ]


def test_default_missing_measurement_uses_structural_reason_before_storage(tmp_path):
    arbitrary_reason = "the delayed shipment belongs to synthetic invoice XR-91427"
    denied = arbitrary_reason.encode("utf-8")
    fingerprints = (denied, sha256(denied).digest(), sha256(denied).hexdigest().encode())
    for attempt in range(2):
        recording = tmp_path / f"missing-{attempt}.sqlite"
        with BehaviorRecorder(recording) as recorder:
            with recorder.scenario("measurement") as execution:
                execution.measure("delayed-count", value_type="int", status="missing", reason=arbitrary_reason)
                execution.measure("other-count", value_type="int", status="missing", reason="no sample")
                with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as db:
                    assert db.execute(
                        "SELECT value_int, status, reason FROM measurements ORDER BY rowid"
                    ).fetchall() == [
                        (None, "missing", "missing_measurement"), (None, "missing", "missing_measurement"),
                    ]
                assert recording.with_name(recording.name + "-wal").is_file()
                for live_file in tmp_path.glob(recording.name + "*"):
                    assert all(value not in live_file.read_bytes() for value in fingerprints)
        portable = tmp_path / f"missing-main-only-{attempt}.sqlite"
        shutil.copyfile(recording, portable)
        with closing(sqlite3.connect(portable.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            assert db.execute("SELECT status, reason FROM measurements").fetchall() == [
                ("missing", "missing_measurement"), ("missing", "missing_measurement"),
            ]
        assert all(value not in portable.read_bytes() for value in fingerprints)


@pytest.mark.parametrize(
    ("tier", "field"),
    [("T1", "state.ledger-summary"), ("T2", "payload")],
    ids=["state-projection", "event-payload"],
)
def test_capture_selective_retention_preserves_only_granted_members(tmp_path, tier, field):
    denied = "ordinary unapproved note for this fixture"
    denied_nested = "ordinary unapproved nested comment"
    content = {
        "approved": 7,
        "candidate_note": denied,
        "group": {"~approved/total": False, "another": denied_nested},
    }
    forbidden = tuple(
        item for value in (denied, denied_nested)
        for item in (value.encode("utf-8"), sha256(value.encode("utf-8")).hexdigest().encode("ascii"))
    )
    source = tmp_path / "selective.sqlite"
    # An explicit member grant narrows even an existing whole-field grant.
    with BehaviorRecorder(
        source, tier=tier, allow_fields=(field,),
        allow_members={field: ("/approved", "/group/~0approved~1total")},
    ) as recorder:
        with recorder.scenario("members") as execution:
            if tier == "T1":
                witness = execution.business_event(
                    "ledger.counted", source_id="fixture", source_event_id="snapshot", component="fixture",
                )
                item = execution.record_object("ledger")
                execution.state(item, witness, phase="after", projection="ledger-summary", value=content)
            else:
                execution.business_event(
                    "ledger.counted", source_id="fixture", source_event_id="snapshot",
                    component="fixture", payload=content,
                )
            assert source.with_name(source.name + "-wal").is_file()
            live_leak = any(marker in sibling.read_bytes()
                            for sibling in tmp_path.glob(f"{source.name}*") for marker in forbidden)

    isolated = tmp_path / "closed"
    isolated.mkdir()
    portable = isolated / "selective.sqlite"
    shutil.copyfile(source, portable)
    with closing(sqlite3.connect(portable.as_uri() + "?mode=ro", uri=True)) as reader:
        if tier == "T1":
            body, details, state_id = reader.execute(
                "SELECT a.body_text, e.details_json, s.state_id FROM object_states s "
                "JOIN events e ON (s.run_id,s.execution_id,s.event_id)=(e.run_id,e.execution_id,e.event_id) "
                "JOIN artifacts a ON (s.run_id,s.execution_id,s.state_ref)=(a.run_id,a.execution_id,a.artifact_id)"
            ).fetchone()
            retained = next((entry["fields"] for entry in json.loads(details).get("state_retention", [])
                             if entry["state_id"] == state_id), {})
        else:
            body, details = reader.execute(
                "SELECT a.body_text, e.details_json FROM events e "
                "JOIN artifacts a ON (e.run_id,e.execution_id,e.payload_ref)=(a.run_id,a.execution_id,a.artifact_id)"
            ).fetchone()
            retained = json.loads(details).get("payload_retention", {})
        observed = json.loads(body)
        assert observed["approved"] == 7 and type(observed["approved"]) is int
        assert observed["group"]["~approved/total"] is False
        assert reader.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
    portable_leak = any(marker in portable.read_bytes() for marker in forbidden)
    assert not live_leak and not portable_leak, f"ungiven member survives: live={live_leak}, portable={portable_leak}"
    assert set(isolated.iterdir()) == {portable}
    assert set(observed) == {"approved", "group"}
    assert set(observed["group"]) == {"~approved/total"}
    assert retained["/candidate_note"] == {"status": "not_collected", "reason": "member_not_allowed"}
    assert retained["/group/another"] == {"status": "not_collected", "reason": "member_not_allowed"}


@pytest.mark.parametrize(
    "field",
    [pytest.param("check.label", id="check-label"), pytest.param("object.key", id="object-key")],
)
def test_capture_exact_value_grants_keep_permitted_and_withhold_unknown(tmp_path, field):
    approved = "fixture-approved-v16"
    unapproved = approved + "-new-55123d"
    raw = unapproved.encode("utf-8")
    encoded = json.dumps(unapproved).encode("utf-8")
    digests = tuple(sha256(value) for value in (raw, encoded))
    forbidden = (raw, *(digest.digest() for digest in digests), *(digest.hexdigest().encode() for digest in digests))

    def exposed(path):
        file_bytes = path.read_bytes()
        return any(value in file_bytes for value in forbidden)

    def read_paths(path, *, immutable=False):
        uri = path.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True)) as db:
            if field == "check.label":
                return list(db.execute(
                    "SELECT c.assertion_id,a.body_text,a.omitted_reason,a.stored_sha256,a.artifact_id,"
                    "json_extract(e.details_json,'$.fields.label') "
                    "FROM checks c JOIN events e ON (c.run_id,c.execution_id,c.event_id)="
                    "(e.run_id,e.execution_id,e.event_id) "
                    "JOIN artifacts a ON (a.run_id,a.execution_id,a.artifact_id)="
                    "(e.run_id,e.execution_id,json_extract(e.details_json,'$.label_ref')) "
                    "ORDER BY c.assertion_id"
                ))
            return list(db.execute(
                "SELECT e.source_event_id,c.correlation_key,c.correlation_id,"
                "json_extract(e.details_json,'$.object_key_retention') "
                "FROM events e LEFT JOIN correlation_keys c ON (c.run_id,c.execution_id,c.witness_event_id)="
                "(e.run_id,e.execution_id,e.event_id) "
                "WHERE e.kind='fixture.observed' ORDER BY e.source_event_id"
            ))

    omitted_ids = []
    for index in range(2):
        directory = tmp_path / f"run-{index}"
        directory.mkdir()
        path = directory / "recording.sqlite"
        with BehaviorRecorder(
            path, tier="T2", allow_values={field: (approved,)},
            allow_fields=("check.label", "object.key") if index == 0 else (),
        ) as recorder:
            with recorder.scenario("value-grants") as scenario:
                for occurrence, value in (("a-approved", approved), ("b-unknown", unapproved)):
                    if field == "check.label":
                        scenario.check(occurrence, outcome="pass", label=value)
                    else:
                        event = scenario.business_event(
                            "fixture.observed", source_id="fixture", source_event_id=occurrence, component="fixture",
                        )
                        scenario.correlate(scenario.record_object("fixture"), event, namespace="fixture", key=value)
                assert (directory / "recording.sqlite-wal").is_file()
                live_exposure = {item.name: exposed(item) for item in sorted(directory.glob("recording.sqlite*"))}
                live_rows = read_paths(path)

        portable = directory / "main-only"
        portable.mkdir()
        copy = portable / path.name
        shutil.copyfile(path, copy)
        assert list(portable.iterdir()) == [copy]
        closed_exposure = exposed(copy)
        closed_rows = read_paths(copy, immutable=True)
        assert live_rows == closed_rows
        kept, omitted = closed_rows
        if field == "check.label":
            assert kept[:3] == ("a-approved", json.dumps(approved), None)
        else:
            assert kept[:2] == ("a-approved", approved) and kept[2] is not None
        assert not any(live_exposure.values()) and not closed_exposure, (
            f"{field} withheld before writing, observed exposure {live_exposure}, closed copy {closed_exposure}"
        )
        if field == "check.label":
            assert omitted[:4] == ("b-unknown", None, "value_not_allowed", None)
            assert json.loads(omitted[5]) == {"": {"status": "not_collected", "reason": "value_not_allowed"}}
            omitted_ids.append(omitted[4])
        else:
            assert omitted[:3] == ("b-unknown", None, None)
            disposition, = json.loads(omitted[3])
            assert (disposition["status"], disposition["reason"]) == ("not_collected", "value_not_allowed")
    if omitted_ids:
        assert len(set(omitted_ids)) == 2


def _measurement_reason_fingerprints(reason):
    encoded = reason.encode("utf-8")
    digest = sha256(encoded)
    return encoded, digest.digest(), digest.hexdigest().encode("ascii")


def _measurement_reason_exposures(files, fingerprints):
    return sorted(path.name for path in files if any(value in path.read_bytes() for value in fingerprints))


@pytest.mark.parametrize("tier", [None, "T0", "T1", "T2"], ids=["default", "T0", "T1", "T2"])
def test_behavior_measurement_discards_unapproved_reasons(tmp_path, capfdbinary, caplog, tier):
    reason = "the delivery worksheet lists a projected count of about seventy"
    fingerprints = _measurement_reason_fingerprints(reason)
    statuses = ("missing", "redacted", "truncated", "invalid", "not_collected", "not_applicable")
    exact = 2**53 + 1
    expected_values = [("present", exact, "integer"), *((status, None, "null") for status in sorted(statuses))]
    expected_reasons = [("present", None), *((status, f"{status}_measurement") for status in sorted(statuses))]
    exposures = {}
    reopened_reasons = []
    options = {} if tier is None else {"tier": tier}
    for attempt in range(2):
        recording = tmp_path / f"measurement-{attempt}.sqlite"
        with BehaviorRecorder(recording, **options) as recorder:
            with recorder.scenario("typed measurement") as execution:
                execution.measure("present", exact, value_type="int", reason=reason)
                for status in statuses:
                    execution.measure(status, value_type="int", status=status, reason=reason)
                live_files = sorted(tmp_path.glob(recording.name + "*"))
                assert {path.name for path in live_files} == {
                    recording.name, recording.name + "-wal", recording.name + "-shm",
                }
                exposed = _measurement_reason_exposures(live_files, fingerprints)
                if exposed:
                    exposures[f"live-{attempt}"] = exposed

        portable_dir = tmp_path / f"measurement-closed-{attempt}"
        portable_dir.mkdir()
        portable = portable_dir / recording.name
        shutil.copyfile(recording, portable)
        with closing(sqlite3.connect(portable.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
            rows = reader.execute(
                "SELECT d.metric_key, m.status, m.value_int, typeof(m.value_int), m.reason "
                "FROM measurements m JOIN metric_definitions d USING (definition_id) "
                "ORDER BY d.metric_key != 'present', d.metric_key"
            ).fetchall()
            assert [key for key, *_ in rows] == [status for status, *_ in expected_values]
            assert [row[1:4] for row in rows] == expected_values
            assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        assert list(portable_dir.iterdir()) == [portable]
        if _measurement_reason_exposures([portable], fingerprints):
            exposures[f"closed-{attempt}"] = [portable.name]
        reopened_reasons.append([(status, stored_reason) for _, status, _, _, stored_reason in rows])

    output = capfdbinary.readouterr()
    diagnostics = output.out + output.err + caplog.text.encode("utf-8")
    assert not exposures, f"unapproved measurement reason or digest reached SQLite files: {exposures}"
    assert not any(value in diagnostics for value in fingerprints)
    assert reopened_reasons == [expected_reasons, expected_reasons]


def test_behavior_witnessed_timeout_discards_unapproved_reason(tmp_path, capfdbinary, caplog):
    reason = "the delivery worksheet includes an estimate for the afternoon truck"
    fingerprints = _measurement_reason_fingerprints(reason)
    lower = 2**53 + 1
    exposures = {}
    reopened_reasons = []
    cutoff_ids = []
    for attempt in range(2):
        recording = tmp_path / f"timeout-{attempt}.sqlite"
        with _blocked_local_task() as (future, _), BehaviorRecorder(recording) as recorder:
            with recorder.scenario("witnessed bound") as execution:
                with pytest.raises(TimeoutError) as raised:
                    with execution.wait("worker") as wait:
                        try:
                            future.result(timeout=0.02)
                        except TimeoutError as error:
                            native_error = error
                            assert future.running() and not future.done()
                            wait.cutoff("timeout", unfinished=True)
                            execution.measure_censored(
                                "elapsed", lower, value_type="int", unit="as", inclusive=True,
                                reason=reason, cutoff=wait,
                            )
                            raise
                assert raised.value is native_error
                live_files = sorted(tmp_path.glob(recording.name + "*"))
                assert {path.name for path in live_files} == {
                    recording.name, recording.name + "-wal", recording.name + "-shm",
                }
                exposed = _measurement_reason_exposures(live_files, fingerprints)
                if exposed:
                    exposures[f"live-{attempt}"] = exposed

        portable_dir = tmp_path / f"timeout-closed-{attempt}"
        portable_dir.mkdir()
        portable = portable_dir / recording.name
        shutil.copyfile(recording, portable)
        with closing(sqlite3.connect(portable.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
            (measurement,) = reader.execute(
                "SELECT d.metric_key, d.value_type, m.status, m.value_int, m.censor_lower_int, "
                "typeof(m.censor_lower_int), m.censor_inclusive, m.censor_event_id, m.witness_event_id, "
                "e.kind, e.source_id, e.witness_class, o.status, o.native_outcome, o.exception_type, m.reason "
                "FROM measurements m JOIN metric_definitions d USING (definition_id) "
                "JOIN events e ON (e.run_id,e.execution_id,e.event_id) = (m.run_id,m.execution_id,m.censor_event_id) "
                "JOIN operations o ON (o.run_id,o.execution_id,o.end_event_id) = (e.run_id,e.execution_id,e.event_id)"
            ).fetchall()
            assert measurement[:7] == ("elapsed", "int", "censored", None, lower, "integer", 1)
            assert measurement[7] and measurement[7] == measurement[8]
            cutoff_ids.append(measurement[7])
            assert measurement[9:15] == (
                "function.timeout", "application", "app_reported", "timeout", "exception", "TimeoutError",
            )
            reopened_reasons.append(measurement[-1])
            assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        assert list(portable_dir.iterdir()) == [portable]
        if _measurement_reason_exposures([portable], fingerprints):
            exposures[f"closed-{attempt}"] = [portable.name]

    output = capfdbinary.readouterr()
    diagnostics = output.out + output.err + caplog.text.encode("utf-8")
    assert not exposures, f"unapproved cutoff reason or digest reached SQLite files: {exposures}"
    assert not any(value in diagnostics for value in fingerprints)
    assert reopened_reasons == ["cutoff_observed", "cutoff_observed"]
    assert len(set(cutoff_ids)) == 2


def _r17_reason_markers(*reasons):
    return tuple(
        marker
        for reason in reasons
        for marker in (
            reason.encode("utf-8"),
            sha256(reason.encode("utf-8")).digest(),
            sha256(reason.encode("utf-8")).hexdigest().encode("ascii"),
        )
    )


def _r17_recording_reason_leaks(path, markers):
    return [
        part.name
        for part in (path, path.with_suffix(path.suffix + "-wal"), path.with_suffix(path.suffix + "-shm"))
        if part.exists() and any(marker in part.read_bytes() for marker in markers)
    ]


def _r17_diagnostic_reason_leaks(capsys, caplog, markers):
    captured = capsys.readouterr()
    diagnostics = (captured.out + captured.err + caplog.text).encode("utf-8")
    return sum(marker in diagnostics for marker in markers)


def test_check_reason_omits_unapproved_text_and_keeps_witness(tmp_path, capsys, caplog):
    import logging

    caplog.set_level(logging.DEBUG, logger="evidattice")
    reasons = (
        "The next dashboard draft still needs a final regional count.",
        "The afternoon inventory count has not been entered.",
    )
    markers = _r17_reason_markers(*reasons)
    leaks = {}
    observations = []
    for index, options in enumerate(({}, {"tier": "T2"})):
        recording = tmp_path / f"checked-{index}.sqlite"
        with BehaviorRecorder(recording, **options) as recorder:
            with recorder.scenario("check-reason-privacy") as execution:
                reported = [
                    (execution.check("review", outcome="fail", reason=reasons[0]), "review", "fail"),
                    (execution.check("inventory", outcome="unknown", reason=reasons[1]), "inventory", "unknown"),
                    (execution.check("healthy", outcome="pass"), "healthy", "pass"),
                ]
                assert recording.with_suffix(".sqlite-wal").is_file()
                leaks[f"live-{index}"] = _r17_recording_reason_leaks(recording, markers)

        portable = tmp_path / f"checked-main-only-{index}.sqlite"
        shutil.copyfile(recording, portable)
        assert not list(tmp_path.glob(recording.name + "-*"))
        leaks[f"closed-{index}"] = _r17_recording_reason_leaks(portable, markers)
        with closing(sqlite3.connect(portable.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
            rows = reader.execute(
                "SELECT c.assertion_id, c.outcome, c.reason, c.event_id, e.kind, e.source_id, "
                "e.provenance, e.witness_class FROM checks c JOIN events e "
                "ON (c.run_id, c.execution_id, c.event_id) = (e.run_id, e.execution_id, e.event_id)"
            ).fetchall()
        by_assertion = {row[0]: row[1:] for row in rows}
        assert len(rows) == len(by_assertion) == len(reported)
        for event, assertion_id, outcome in reported:
            result, reason, event_id, kind, source, provenance, witness = by_assertion[assertion_id]
            assert (result, event_id, kind, source, provenance, witness) == (
                outcome, event.event_id, "check.recorded", "application", "declared", "app_reported",
            )
            observations.append(reason)

    assert not any(leaks.values()), f"check reason markers found in recording files: {leaks}"
    assert _r17_diagnostic_reason_leaks(capsys, caplog, markers) == 0
    assert observations == [None] * 6


def test_coverage_reason_is_categorized_and_preserves_terminal_witness(tmp_path, capsys, caplog):
    from datetime import datetime, timedelta, timezone
    import logging

    from evidattice.behavior import BehaviorObservation, BehaviorProducer

    caplog.set_level(logging.DEBUG, logger="evidattice")
    reasons = (
        "The controller had to set aside the late alphabetical review.",
        "The office count is still awaiting an afternoon handoff.",
    )
    markers = _r17_reason_markers(*reasons)
    sink = tmp_path / "reason-fixture-receipts.sqlite"
    scopes_and_reasons = (
        ("reported-a", reasons[0]), ("reported-b", reasons[1]), ("healthy", None), ("sampled", reasons[0]),
    )
    with closing(sqlite3.connect(sink)) as writer:
        writer.execute("CREATE TABLE terminal (name TEXT PRIMARY KEY, ordinal INTEGER, sampled INTEGER)")
        writer.executemany("INSERT INTO terminal VALUES (?, ?, ?)", [
            (name, ordinal, name == "sampled") for ordinal, (name, _) in enumerate(scopes_and_reasons)
        ])
        writer.commit()

    now = datetime.now(timezone.utc)
    leaks = {}
    observations = []
    for index, options in enumerate(({}, {"tier": "T1"})):
        def observe_terminal():
            with closing(sqlite3.connect(sink.as_uri() + "?mode=ro", uri=True)) as reader:
                ordinal, sampled = reader.execute(
                    "SELECT ordinal, sampled FROM terminal WHERE name=?", (name,),
                ).fetchone()
            return BehaviorObservation(f"terminal-{ordinal}", coverage=scope, sampled=bool(sampled))

        producer = BehaviorProducer(
            "reason-reader", "reason-fixture", "business", "fixture.terminal", "coverage-reason-privacy",
            mode="observe", observer=observe_terminal,
        )
        recording = tmp_path / f"covered-{index}.sqlite"
        with BehaviorRecorder(recording, producers=(producer,), **options) as recorder:
            with recorder.scenario("coverage-reason-privacy") as execution:
                expected_receipts = {}
                for ordinal, (name, reason) in enumerate(scopes_and_reasons):
                    scope = execution.declare_coverage(
                        source_id="reason-fixture", family="business", population={"name": name},
                        predicate={"sealed": True}, window_start=now - timedelta(minutes=2),
                        window_end=now - timedelta(minutes=1), terminal_barrier=f"{name}-sealed",
                        expected_inputs=(),
                    )
                    witness = execution.observe_event(producer)
                    execution.complete_coverage(scope, witness=witness, reason=reason)
                    expected_receipts[scope.coverage_id] = (name, witness.event_id, f"terminal-{ordinal}")
                assert recording.with_suffix(".sqlite-wal").is_file()
                leaks[f"live-{index}"] = _r17_recording_reason_leaks(recording, markers)

        portable = tmp_path / f"covered-main-only-{index}.sqlite"
        shutil.copyfile(recording, portable)
        assert not list(tmp_path.glob(recording.name + "-*"))
        leaks[f"closed-{index}"] = _r17_recording_reason_leaks(portable, markers)
        with closing(sqlite3.connect(portable.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
            rows = reader.execute(
                "SELECT c.coverage_id, c.status, c.reason, c.completion_event_id, e.source_event_id, "
                "e.kind, e.source_id, e.provenance, e.witness_class, e.details_json "
                "FROM coverage c JOIN events e ON (c.run_id, c.execution_id, c.completion_event_id) "
                "= (e.run_id, e.execution_id, e.event_id)"
            ).fetchall()
        assert len(rows) == len(expected_receipts)
        result = {}
        for row in rows:
            identifier, status, reason, event_id, occurrence, kind, source, provenance, witness, details = row
            name, expected_event_id, expected_occurrence = expected_receipts[identifier]
            assert (event_id, occurrence, kind, source, provenance, witness) == (
                expected_event_id, expected_occurrence, "fixture.terminal", "reason-fixture", "observed",
                "boundary_adapter",
            )
            assert json.loads(details)["coverage"]["coverage_id"] == identifier
            assert status == ("complete" if name == "healthy" else "partial")
            result[name] = reason
        observations.append(result)

    assert not any(leaks.values()), f"coverage reason markers found in recording files: {leaks}"
    assert _r17_diagnostic_reason_leaks(capsys, caplog, markers) == 0
    assert observations == [{
        "reported-a": "completion_reported_incomplete", "reported-b": "completion_reported_incomplete",
        "healthy": None, "sampled": "sampled",
    }] * 2


def test_behavior_concurrent_threads_persist_independent_source_witnesses(tmp_path):
    from threading import Barrier

    from evidattice.behavior import BehaviorProducer

    recording = tmp_path / "concurrent.sqlite"
    rendezvous = Barrier(2, timeout=5)
    application = BehaviorProducer(
        "alpha-app", "alpha-source", "business", "fixture.reported", "alpha", component="fixture",
    )
    test = BehaviorProducer(
        "beta-test", "beta-source", "check", "fixture.checked", "beta", mode="test", component="fixture",
    )
    with BehaviorRecorder(recording, producers=(application, test)) as recorder:
        def record(scenario_id, producer, reading):
            with recorder.scenario(scenario_id) as execution:
                rendezvous.wait()
                event = execution.submit_event(producer, source_event_id="shared-occurrence")
                assert execution.submit_event(producer, source_event_id="shared-occurrence") == event
                execution.measure("reading", reading, value_type="int")
                return execution.execution_id, event.event_id

        with ThreadPoolExecutor(max_workers=2) as threads:
            alpha = threads.submit(record, "alpha", application, 11)
            beta = threads.submit(record, "beta", test, 22)
            alpha_execution, alpha_event = alpha.result(timeout=10)
            beta_execution, beta_event = beta.result(timeout=10)

    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as reader:
        assert reader.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        assert reader.execute(
            "SELECT s.scenario_id, s.execution_id, e.event_id, e.source_id, e.source_event_id, "
            "       e.kind, e.witness_class FROM scenario_executions s "
            "JOIN events e ON (e.run_id,e.execution_id)=(s.run_id,s.execution_id) "
            "WHERE e.family IN ('business','check') ORDER BY s.scenario_id"
        ).fetchall() == [
            ("alpha", alpha_execution, alpha_event, "alpha-source", "shared-occurrence",
             "fixture.reported", "app_reported"),
            ("beta", beta_execution, beta_event, "beta-source", "shared-occurrence",
             "fixture.checked", "test_reported"),
        ]
        assert reader.execute(
            "SELECT s.scenario_id, m.value_int, e.source_id, e.witness_class "
            "FROM scenario_executions s "
            "JOIN measurements m ON (m.run_id,m.execution_id)=(s.run_id,s.execution_id) "
            "JOIN events e ON (e.run_id,e.execution_id,e.event_id,e.source_id)="
            "                 (m.run_id,m.execution_id,m.witness_event_id,m.source_id) "
            "ORDER BY s.scenario_id"
        ).fetchall() == [("alpha", 11, "application", "app_reported"), ("beta", 22, "application", "app_reported")]


@pytest.mark.parametrize("phase", ["entry", "finish"])
@pytest.mark.parametrize("native_outcome", ["return", "raise"])
def test_behavior_operation_storage_failure_preserves_native_outcome(tmp_path, phase, native_outcome):
    class NativeFailure(Exception):
        pass

    recording = tmp_path / "operation-storage-failure.sqlite"
    failure = NativeFailure("application exception")
    expected_value = object()
    body_ran = []
    with BehaviorRecorder(recording) as recorder:
        with recorder.scenario("native-result") as execution:
            with closing(sqlite3.connect(recording)) as fault:
                if phase == "entry":
                    fault.execute(
                        "CREATE TRIGGER inject_start_failure BEFORE INSERT ON operations "
                        "BEGIN SELECT RAISE(ABORT, 'synthetic operation start storage failure'); END"
                    )
                else:
                    fault.execute(
                        "CREATE TRIGGER inject_finish_failure BEFORE UPDATE OF status ON operations "
                        "WHEN NEW.status IN ('returned', 'exception') "
                        "BEGIN SELECT RAISE(ABORT, 'synthetic operation finish storage failure'); END"
                    )
                fault.commit()

            def application():
                with execution.operation("ordinary work"):
                    body_ran.append(True)
                    if native_outcome == "raise":
                        raise failure
                    return expected_value

            if native_outcome == "return":
                assert application() is expected_value
            else:
                with pytest.raises(NativeFailure) as raised:
                    application()
                assert raised.value is failure
            assert body_ran == [True]

    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as reader:
        assert reader.execute("SELECT close_state FROM runs").fetchall() == [("incomplete",)]
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        expected_events = [] if phase == "entry" else [("function.start",)]
        expected_operations = [] if phase == "entry" else [("incomplete", None, None)]
        assert reader.execute("SELECT kind FROM events").fetchall() == expected_events
        assert reader.execute("SELECT status, native_outcome, end_event_id FROM operations").fetchall() == expected_operations


def test_behavior_active_scope_cannot_certify_close_then_healthy_file_stays_immutable(tmp_path):
    recording = tmp_path / "early-close.sqlite"
    recorder = BehaviorRecorder(recording)
    try:
        with recorder.scenario("active") as execution:
            execution.measure("committed", 42, value_type="int")
            with pytest.raises(RuntimeError, match="Exit all behavior scenarios"):
                recorder.close()
            with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as reader:
                assert reader.execute("SELECT close_state, ended_at FROM runs").fetchall() == [("open", None)]
                assert reader.execute("SELECT ended_at FROM scenario_executions").fetchall() == [(None,)]
            execution.measure("after-early-close", 43, value_type="int")
    finally:
        recorder.close()

    assert list(tmp_path.iterdir()) == [recording]
    before = recording.read_bytes()
    recorder.close()
    with pytest.raises(RuntimeError):
        execution.measure("after-successful-close", 44, value_type="int")
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        assert reader.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert reader.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert reader.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]
        assert reader.execute("SELECT value_int FROM measurements ORDER BY value_int").fetchall() == [(42,), (43,)]
    assert recording.read_bytes() == before
    assert list(tmp_path.iterdir()) == [recording]


@pytest.mark.parametrize("phase", ["recording", "finalization"])
def test_behavior_abrupt_interruption_preserves_committed_facts_without_clean_close(tmp_path, phase):
    from pathlib import Path
    import subprocess
    import sys

    from evidattice import behavior

    recording = tmp_path / "interrupted.sqlite"
    child = subprocess.run(
        [sys.executable, "-IB", "-c", """
import os
from pathlib import Path
import sqlite3
import sys

from evidattice import behavior

recording, phase, installed_source, expected_sqlite = sys.argv[1:]
if sys.flags.optimize or Path(behavior.__file__).resolve() != Path(installed_source):
    raise RuntimeError("the child did not load the selected installed behavior recorder")
if sqlite3.sqlite_version != expected_sqlite:
    raise RuntimeError("the child did not load the selected SQLite runtime")


def interrupt():
    print(phase, flush=True)
    os._exit(73)


if phase == "finalization":
    def stop_during_finalization(connection, **_):
        if connection.execute("PRAGMA journal_mode").fetchone() != ("wal",):
            raise RuntimeError("the file reached a different finalization boundary")
        interrupt()

    behavior.finalize_connection = stop_during_finalization

with behavior.BehaviorRecorder(recording) as recorder:
    with recorder.scenario("interrupted") as execution:
        execution.measure("committed", 42, value_type="int")
        if phase == "recording":
            with execution.operation("unfinished work"):
                interrupt()
""", str(recording), phase, str(Path(behavior.__file__).resolve()), sqlite3.sqlite_version],
        cwd=tmp_path, capture_output=True, text=True, timeout=15, check=False,
    )
    assert (child.returncode, child.stdout.strip(), child.stderr) == (73, phase, "")

    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as reader:
        assert reader.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        assert reader.execute(
            "SELECT s.scenario_id, m.value_int, e.source_id, e.witness_class "
            "FROM scenario_executions s "
            "JOIN measurements m ON (m.run_id,m.execution_id)=(s.run_id,s.execution_id) "
            "JOIN events e ON (e.run_id,e.execution_id,e.event_id,e.source_id)="
            "                 (m.run_id,m.execution_id,m.witness_event_id,m.source_id)"
        ).fetchall() == [("interrupted", 42, "application", "app_reported")]
        state, ended_at = reader.execute("SELECT close_state, ended_at FROM runs").fetchone()
        if phase == "recording":
            assert (state, ended_at) == ("open", None)
            assert reader.execute("SELECT ended_at FROM scenario_executions").fetchall() == [(None,)]
            assert reader.execute("SELECT status, end_event_id FROM operations").fetchall() == [("running", None)]
        else:
            assert state in {"open", "incomplete"}
            assert reader.execute("SELECT native_outcome FROM scenario_executions").fetchall() == [("returned",)]


@pytest.mark.parametrize(
    "limits, reason", [
        ({"max_pending_items": 1}, "queue_items"),
        ({"max_pending_items": 32, "max_pending_bytes": 4096}, "queue_bytes"),
    ],
)
def test_behavior_admission_bounds_inflight_retained_work(tmp_path, monkeypatch, limits, reason):
    import gc
    import tracemalloc

    from evidattice import behavior

    path = tmp_path / "bounded.sqlite"
    blocked, release = Event(), Event()
    insert = behavior.insert_row

    def stall(connection, table, row, **kwargs):
        if table == "events" and row["source_event_id"] == "inflight":
            blocked.set()
            release.wait(3)
        return insert(connection, table, row, **kwargs)

    monkeypatch.setattr(behavior, "insert_row", stall)
    body = {"keep": "a" * 2500, "private": "not approved"}
    dropped = 160
    with BehaviorRecorder(path, tier="T2", allow_members={"payload": ["/keep"]}, **limits) as recorder:
        with recorder.scenario("bounded") as execution:
            def submit(occurrence, payload):
                return execution.business_event(
                    "fixture.reported", source_id="source", source_event_id=occurrence,
                    component="fixture", payload=payload, defer=True,
                )

            execution.business_event(
                "fixture.reported", source_id="source", source_event_id="previous", component="fixture",
            )
            admitted = submit("inflight", body)
            try:
                assert blocked.wait(5)
                pending = admitted.state
                body["keep"] = "mutated"
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
                    visible = reader.execute("SELECT source_event_id FROM events ORDER BY source_event_id").fetchall()
                rejections = 0
                gc.collect()
                tracemalloc.start()
                try:
                    before = tracemalloc.get_traced_memory()[0]
                    for index in range(dropped):
                        receipt = submit(f"lost-{index}", {"keep": f"{index:04}" * 625})
                        rejections += not receipt.accepted and receipt.state == "rejected" and receipt.reason == reason
                    gc.collect()
                    retained_bytes = tracemalloc.get_traced_memory()[0] - before
                finally:
                    tracemalloc.stop()
                assert (pending, visible, rejections) == ("pending", [("previous",)], dropped)
                assert retained_bytes < 262_144
                assert recorder.loss_counts == {reason: dropped}
            finally:
                release.set()
            assert admitted.accepted and admitted.result(5).event_id
            assert admitted.state == "committed"

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
        state, policy = reader.execute("SELECT close_state, policy_json FROM runs").fetchone()
        assert (state, json.loads(policy)["capture_loss"]) == ("incomplete", {reason: dropped})
        assert reader.execute("SELECT source_event_id FROM events ORDER BY source_event_id").fetchall() == [
            ("inflight",), ("previous",),
        ]
        assert reader.execute("SELECT body_text FROM artifacts").fetchall() == [
            (json.dumps({"keep": "a" * 2500}, separators=(",", ":")),),
        ]


def test_behavior_admitted_fact_can_fail_atomically_before_commit(tmp_path, monkeypatch):
    from evidattice import behavior
    from evidattice import RecorderError

    path = tmp_path / "precommit.sqlite"
    blocked, release = Event(), Event()
    insert = behavior.insert_row
    inside_artifacts = []

    def stall_after_artifact(connection, table, row, **kwargs):
        if table == "events" and row["source_event_id"] == "failed":
            inside_artifacts[:] = connection.execute("SELECT body_text FROM artifacts ORDER BY body_text").fetchall()
            blocked.set()
            release.wait(3)
        return insert(connection, table, row, **kwargs)

    monkeypatch.setattr(behavior, "insert_row", stall_after_artifact)
    with BehaviorRecorder(path, tier="T2", allow_fields=["payload"]) as recorder:
        with recorder.scenario("rollback") as execution:
            def submit(occurrence, *, defer=False):
                return execution.business_event(
                    "fixture.reported", source_id="source", source_event_id=occurrence,
                    component="fixture", payload={"fact": occurrence}, defer=defer,
                )

            previous = submit("valid")
            with closing(sqlite3.connect(path)) as fault:
                fault.execute(
                    "CREATE TRIGGER inject_event_failure BEFORE INSERT ON events WHEN NEW.source_event_id='failed' "
                    "BEGIN SELECT RAISE(ABORT, 'synthetic fact storage failure'); END"
                )
                fault.commit()
            admitted = submit("failed", defer=True)
            try:
                assert blocked.wait(5)
                assert admitted.accepted and admitted.state == "pending"
                assert inside_artifacts == [('{"fact":"failed"}',), ('{"fact":"valid"}',)]
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
                    assert reader.execute("SELECT event_id FROM events").fetchall() == [(previous.event_id,)]
                    assert reader.execute("SELECT body_text FROM artifacts").fetchall() == [('{"fact":"valid"}',)]
            finally:
                release.set()
            with pytest.raises(RecorderError, match="storage_error"):
                admitted.result(5)
            assert admitted.accepted and admitted.state == "failed" and admitted.reason == "storage_error"
            assert recorder.loss_counts == {"storage_error": 1}
            following = submit("following")

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
        state, policy = reader.execute("SELECT close_state, policy_json FROM runs").fetchone()
        assert (state, json.loads(policy)["capture_loss"]) == ("incomplete", {"storage_error": 1})
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        assert reader.execute(
            "SELECT event_id, source_id, source_event_id, witness_class, a.body_text FROM events e "
            "JOIN artifacts a ON (e.run_id,e.execution_id,e.payload_ref)=(a.run_id,a.execution_id,a.artifact_id) "
            "ORDER BY e.source_event_id"
        ).fetchall() == [
            (following.event_id, "source", "following", "app_reported", '{"fact":"following"}'),
            (previous.event_id, "source", "valid", "app_reported", '{"fact":"valid"}'),
        ]
        assert reader.execute("SELECT count(*) FROM artifacts").fetchone() == (2,)


def test_behavior_waiting_fact_freezes_retained_input_and_replays_after_scope_drains(tmp_path, monkeypatch):
    from evidattice import behavior

    path = tmp_path / "queued-freeze.sqlite"
    blocked, release = Event(), Event()
    insert = behavior.insert_row

    def stall(connection, table, row, **kwargs):
        if table == "events" and row["source_event_id"] == "first":
            blocked.set()
            if not release.wait(5):
                raise RuntimeError("the queued caller did not release the fixture writer")
        return insert(connection, table, row, **kwargs)

    monkeypatch.setattr(behavior, "insert_row", stall)
    body = {"kept": {"values": [7]}, "ignored": "excluded-payload-value"}
    metadata = {"label": ["admitted"], "password": "excluded-source-value"}
    with BehaviorRecorder(
        path, tier="T2", allow_fields=["source_metadata"], allow_members={"payload": ["/kept"]},
        max_pending_items=3,
    ) as recorder:
        with recorder.scenario("queued-freeze") as execution:
            def submit(occurrence, **fields):
                return execution.business_event(
                    "fixture.reported", source_id="source", source_event_id=occurrence,
                    component="fixture", defer=True, **fields,
                )

            first = submit("first")
            try:
                assert blocked.wait(5)
                queued = submit("queued", payload=body, source_metadata=metadata)
                assert first.state == queued.state == "pending"
                body["kept"]["values"][0] = 9
                metadata["label"][0] = "after-admission"
                replay = submit(
                    "queued", payload={"kept": {"values": [7]}, "ignored": "irrelevant-replay-value"},
                    source_metadata={"label": ["admitted"], "password": "irrelevant-replay-source"},
                )
                assert replay.accepted and replay.state == "pending"
            finally:
                release.set()
        assert first.state == queued.state == replay.state == "committed"
        assert queued.result(5) == replay.result(5)
        assert recorder.loss_counts == {}

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        close_state, policy = reader.execute("SELECT close_state, policy_json FROM runs").fetchone()
        assert (close_state, json.loads(policy)["capture_loss"]) == ("clean", {})
        assert reader.execute("SELECT source_event_id FROM events ORDER BY source_event_id").fetchall() == [
            ("first",), ("queued",),
        ]
        event_id, details, retained = reader.execute(
            "SELECT e.event_id, e.details_json, a.body_text FROM events e "
            "JOIN artifacts a ON (e.run_id,e.execution_id,e.payload_ref)=(a.run_id,a.execution_id,a.artifact_id)"
        ).fetchone()
        assert event_id == queued.result(5).event_id
        assert json.loads(retained) == {"kept": {"values": [7]}}
        assert json.loads(details)["metadata"] == {"label": ["admitted"]}
        assert reader.execute("SELECT count(*) FROM artifacts").fetchone() == (1,)
    persisted = path.read_bytes()
    assert b"excluded-payload-value" not in persisted
    assert b"excluded-source-value" not in persisted


@pytest.mark.parametrize("phase", ["scenario", "timeout", "deadline"])
@pytest.mark.parametrize("native_outcome", ["returned", "exception"])
@pytest.mark.parametrize("storage_fault", [False, True], ids=["healthy", "storage-error"])
def test_behavior_storage_failure_at_scenario_or_cutoff_preserves_native_result(
    tmp_path, phase, native_outcome, storage_fault,
):
    class NativeFailure(Exception):
        pass

    path = tmp_path / "scenario-or-cutoff.sqlite"
    expected = object()
    native_error = NativeFailure("original application failure")
    body_ran = []

    def work():
        body_ran.append(True)
        if native_outcome == "exception":
            raise native_error
        return expected

    with BehaviorRecorder(path, tier="T2", allow_fields=["payload"]) as recorder:
        with recorder.scenario("prior") as prior:
            committed = prior.business_event(
                "fixture.committed", source_id="fixture-source", source_event_id="prior-occurrence",
                component="fixture", payload={"saved": 42},
            )

        if storage_fault:
            with closing(sqlite3.connect(path)) as fault, fault:
                if phase == "scenario":
                    fault.execute(
                        "CREATE TRIGGER inject_scenario_failure AFTER INSERT ON scenario_executions "
                        "WHEN NEW.scenario_id='probe' "
                        "BEGIN SELECT RAISE(ABORT, 'synthetic scenario storage failure'); END"
                    )
                else:
                    fault.execute(
                        "CREATE TRIGGER inject_cutoff_failure AFTER UPDATE OF status ON operations "
                        "WHEN NEW.status='timeout' "
                        "BEGIN SELECT RAISE(ABORT, 'synthetic cutoff storage failure'); END"
                    )

        def application():
            with recorder.scenario("probe") as execution:
                if phase == "scenario":
                    return work()
                with execution.wait("ordinary wait") as wait:
                    try:
                        return work()
                    finally:
                        wait.cutoff(phase, unfinished=True)

        if native_outcome == "returned":
            assert application() is expected
        else:
            with pytest.raises(NativeFailure) as raised:
                application()
            assert raised.value is native_error
        assert body_ran == [True]

    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        state, policy = reader.execute("SELECT close_state, policy_json FROM runs").fetchone()
        assert (state, json.loads(policy)["capture_loss"]) == (
            ("incomplete", {"storage_error": 1}) if storage_fault else ("clean", {})
        )
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        assert reader.execute(
            "SELECT e.event_id,e.source_id,e.source_event_id,e.witness_class,a.body_text "
            "FROM events e JOIN artifacts a ON (a.run_id,a.execution_id,a.artifact_id)="
            "(e.run_id,e.execution_id,e.payload_ref)"
        ).fetchall() == [(committed.event_id, "fixture-source", "prior-occurrence", "app_reported", '{"saved":42}')]

        scenarios = reader.execute(
            "SELECT scenario_id, native_outcome FROM scenario_executions ORDER BY scenario_id"
        ).fetchall()
        assert scenarios == (
            [("prior", "returned")] if storage_fault and phase == "scenario"
            else [("prior", "returned"), ("probe", native_outcome)]
        )
        observed_operations = reader.execute(
            "SELECT o.status,o.native_outcome,start.kind,finish.kind FROM operations o "
            "JOIN events start ON (start.run_id,start.execution_id,start.event_id)="
            "(o.run_id,o.execution_id,o.start_event_id) "
            "LEFT JOIN events finish ON (finish.run_id,finish.execution_id,finish.event_id)="
            "(o.run_id,o.execution_id,o.end_event_id)"
        ).fetchall()
        cutoff_events = reader.execute(
            "SELECT kind, witness_class FROM events WHERE kind IN ('function.timeout','function.deadline')"
        ).fetchall()
        if phase == "scenario":
            assert (observed_operations, cutoff_events) == ([], [])
        elif storage_fault:
            assert cutoff_events == []
            assert observed_operations in (
                [(native_outcome, native_outcome, "function.start", f"function.{native_outcome}")],
                [("incomplete", None, "function.start", None)],
            )
        else:
            assert observed_operations == [("timeout", native_outcome, "function.start", f"function.{phase}")]
            assert cutoff_events == [(f"function.{phase}", "app_reported")]


@pytest.mark.parametrize(
    "limits, loss_reason",
    [
        ({"max_pending_items": 1}, "queue_items"),
        ({"max_pending_items": 8, "max_pending_bytes": 4096}, "queue_bytes"),
        ({}, "storage_error"),
    ],
    ids=["item-capacity", "byte-capacity", "storage-failure"],
)
def test_behavior_capture_loss_is_scoped_to_the_affected_coverage(tmp_path, monkeypatch, limits, loss_reason):
    from evidattice import RecorderError, behavior
    from evidattice.behavior import BehaviorObservation, BehaviorProducer

    # Advance across the window deterministically. The worker, independent
    # source and recording all exercise real SQLite operations.
    start, end = "2026-01-01T00:00:00+00:00", "2026-01-01T00:01:00+00:00"
    now = "2026-01-01T00:00:30+00:00"
    monkeypatch.setattr(behavior, "_now", lambda: now)
    source = tmp_path / "source.sqlite"
    fixtures = [
        ("affected-input", "affected", "receipt", 0),
        ("healthy-input", "healthy", "receipt", 0),
        ("holding", None, None, 2200),
        ("lost", "affected", "receipt", 2200),
        ("affected-terminal", "affected", None, 0),
        ("healthy-terminal", "healthy", None, 0),
    ]
    with closing(sqlite3.connect(source)) as fixture, fixture:
        fixture.execute("CREATE TABLE receipts (occurrence TEXT PRIMARY KEY, population TEXT, slot TEXT, size INT)")
        fixture.executemany("INSERT INTO receipts VALUES (?, ?, ?, ?)", fixtures)

    requested, populations = None, {}

    def observe():
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader:
            occurrence, population, slot, size = reader.execute(
                "SELECT occurrence, population, slot, size FROM receipts WHERE occurrence=?", (requested,),
            ).fetchone()
        return BehaviorObservation(
            occurrence, coverage=populations.get(population), input_id=slot,
            payload={"fixture": occurrence, "value": "v" * size},
        )

    producer = BehaviorProducer("receipt-reader", "fixture-source", "db", "fixture.receipt", "ledger",
                                mode="observe", observer=observe)
    recording = tmp_path / "coverage.sqlite"
    blocked, release = Event(), Event()
    hold_occurrence = "lost" if loss_reason == "storage_error" else "holding"
    insert = behavior.insert_row

    def stall(connection, table, row, **kwargs):
        if table == "events" and row["source_event_id"] == hold_occurrence:
            blocked.set()
            assert release.wait(10)
        return insert(connection, table, row, **kwargs)

    monkeypatch.setattr(behavior, "insert_row", stall)
    surviving = {}
    with BehaviorRecorder(recording, tier="T2", allow_fields=["payload"], producers=[producer], **limits) as recorder:
        with recorder.scenario("ledger") as execution:
            def emit(occurrence, *, defer=False):
                nonlocal requested
                requested = occurrence
                return execution.observe_event(producer, defer=defer)

            for population in ("affected", "healthy"):
                populations[population] = execution.declare_coverage(
                    source_id="fixture-source", family="db", population={"population": population},
                    predicate={"kind": "receipt"}, window_start=start, window_end=end,
                    terminal_barrier="sealed", expected_inputs=["receipt"],
                )
                surviving[f"{population}-input"] = emit(f"{population}-input")

            if loss_reason == "storage_error":
                with closing(sqlite3.connect(recording)) as fault, fault:
                    fault.execute(
                        "CREATE TRIGGER inject_scoped_loss BEFORE INSERT ON events WHEN NEW.source_event_id='lost' "
                        "BEGIN SELECT RAISE(ABORT, 'synthetic scoped SQLite failure'); END"
                    )
            held = emit(hold_occurrence, defer=True)
            try:
                assert blocked.wait(5)
                assert held.accepted and held.state == "pending"
                if loss_reason != "storage_error":
                    dropped = emit("lost", defer=True)
                    assert not dropped.accepted and dropped.state == "rejected" and dropped.reason == loss_reason
            finally:
                release.set()
            if loss_reason == "storage_error":
                with pytest.raises(RecorderError, match="storage_error"):
                    held.result(5)
                assert held.accepted and held.state == "failed" and held.reason == loss_reason
            else:
                surviving["holding"] = held.result(5)

            assert recorder.loss_counts == {loss_reason: 1}
            now = end
            for population, coverage in populations.items():
                occurrence = f"{population}-terminal"
                surviving[occurrence] = emit(occurrence)
                execution.complete_coverage(coverage, witness=surviving[occurrence])

    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        state, policy = reader.execute("SELECT close_state, policy_json FROM runs").fetchone()
        assert (state, json.loads(policy)["capture_loss"]) == ("incomplete", {loss_reason: 1})
        assert reader.execute(
            "SELECT e.source_event_id,e.event_id,e.execution_id,e.source_id,e.family,e.provenance,e.witness_class, "
            "       json_extract(e.details_json,'$.coverage.coverage_id'), "
            "       json_extract(e.details_json,'$.coverage.input_id'),json_extract(a.body_text,'$.fixture') "
            "FROM events e JOIN artifacts a ON (e.run_id,e.execution_id,e.payload_ref)=(a.run_id,a.execution_id,a.artifact_id) "
            "ORDER BY e.source_event_id"
        ).fetchall() == [
            (occurrence, surviving[occurrence].event_id, execution.execution_id, "fixture-source", "db", "observed",
             "boundary_adapter", None if population is None else populations[population].coverage_id, slot, occurrence)
            for occurrence, population, slot, _ in sorted(fixtures) if occurrence in surviving
        ]
        assert reader.execute("SELECT count(*) FROM events").fetchone() == (len(surviving),)
        assert reader.execute("SELECT count(*) FROM artifacts").fetchone() == (len(surviving),)
        assert reader.execute(
            "SELECT coverage_id,execution_id,source_id,family,expected_inputs_json,available_inputs_json, "
            "       completion_event_id,status,loss_count,reason "
            "FROM coverage ORDER BY json_extract(population_json,'$.population')"
        ).fetchall() == [
            (populations[population].coverage_id, execution.execution_id, "fixture-source", "db", '["receipt"]',
             '["receipt"]', surviving[f"{population}-terminal"].event_id, status, loss_count, reason)
            for population, status, loss_count, reason in (
                ("affected", "partial", 1, "lost_inputs"), ("healthy", "complete", 0, None),
            )
        ]


@pytest.mark.parametrize("completion_first", [False, True], ids=["late-commits-first", "coverage-completes-first"])
def test_behavior_deferred_late_observation_survives_either_coverage_order(tmp_path, monkeypatch, completion_first):
    from evidattice import behavior
    from evidattice.behavior import BehaviorObservation, BehaviorProducer

    start, end = "2026-01-01T00:00:00+00:00", "2026-01-01T00:01:00+00:00"
    now = "2026-01-01T00:00:30+00:00"
    monkeypatch.setattr(behavior, "_now", lambda: now)
    source = tmp_path / "source.sqlite"
    occurrences = [
        ("affected-input", "affected", "slot"), ("healthy-input", "healthy", "slot"),
        ("affected-terminal", "affected", None), ("healthy-terminal", "healthy", None),
        ("affected-late", "affected", "slot"),
    ]
    with closing(sqlite3.connect(source)) as fixture, fixture:
        fixture.execute("CREATE TABLE receipts (occurrence TEXT PRIMARY KEY, population TEXT, slot TEXT)")
        fixture.executemany("INSERT INTO receipts VALUES (?, ?, ?)", occurrences)
        fixture.execute("INSERT INTO receipts VALUES ('after-completion', 'affected', 'slot')")

    requested, populations = None, {}

    def observe():
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader:
            occurrence, population, slot = reader.execute(
                "SELECT occurrence,population,slot FROM receipts WHERE occurrence=?", (requested,),
            ).fetchone()
        return BehaviorObservation(
            occurrence, coverage=populations[population], input_id=slot, payload={"fixture": occurrence},
        )

    producer = BehaviorProducer("receipt-reader", "fixture-source", "db", "fixture.receipt", "ledger",
                                mode="observe", observer=observe)
    path = tmp_path / "coverage.sqlite"
    blocked, release = Event(), Event()
    with BehaviorRecorder(path, tier="T2", allow_fields=["payload"], producers=[producer]) as recorder:
        with recorder.scenario("ledger") as execution:
            def emit(occurrence, *, defer=False):
                nonlocal requested
                requested = occurrence
                return execution.observe_event(producer, defer=defer)

            for population in ("affected", "healthy"):
                populations[population] = execution.declare_coverage(
                    source_id="fixture-source", family="db", population={"population": population},
                    predicate={"kind": "receipt"}, window_start=start, window_end=end,
                    terminal_barrier="sealed", expected_inputs=["slot"],
                )
            witnesses = {name: emit(name) for name in ("affected-input", "healthy-input")}
            now = end
            for name in ("affected-terminal", "healthy-terminal"):
                witnesses[name] = emit(name)
            now = "2026-01-01T00:01:01+00:00"

            def complete():
                for population, coverage in populations.items():
                    execution.complete_coverage(coverage, witness=witnesses[f"{population}-terminal"])

            if completion_first:
                persist = execution._persist_source_event

                def before_transaction(row, *args, **kwargs):
                    if row["source_event_id"] == "affected-late":
                        blocked.set()
                        assert release.wait(10)
                    return persist(row, *args, **kwargs)

                monkeypatch.setattr(execution, "_persist_source_event", before_transaction)
            late = emit("affected-late", defer=True)
            assert late.accepted
            if completion_first:
                with ThreadPoolExecutor(max_workers=1) as threads:
                    try:
                        assert blocked.wait(5)
                        threads.submit(complete).result(5)
                        assert late.state == "pending"
                        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
                            assert reader.execute(
                                "SELECT completion_event_id,status,reason FROM coverage WHERE coverage_id=?",
                                (populations["affected"].coverage_id,),
                            ).fetchone() == (witnesses["affected-terminal"].event_id, "partial", "pending_observations")
                            assert reader.execute(
                                "SELECT count(*) FROM events WHERE source_event_id='affected-late'"
                            ).fetchone() == (0,)
                    finally:
                        release.set()
            late_error = None
            try:
                witnesses["affected-late"] = late.result(5)
            except ValueError as error:
                late_error = str(error)
            if not completion_first:
                complete()
            if late_error is None:
                assert emit("affected-late") == witnesses["affected-late"]
                with pytest.raises(ValueError, match="coverage is already finalized"):
                    emit("after-completion")
            live_losses = recorder.loss_counts

    assert not list(tmp_path.glob("coverage.sqlite-*"))
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        close_state, policy = reader.execute("SELECT close_state,policy_json FROM runs").fetchone()
        populations_seen = reader.execute(
            "SELECT json_extract(c.population_json,'$.population'),c.execution_id,c.source_id,c.family, "
            "c.status,c.reason,c.loss_count,c.available_inputs_json,e.source_event_id,e.witness_class "
            "FROM coverage c JOIN events e ON (c.run_id,c.execution_id,c.completion_event_id)="
            "(e.run_id,e.execution_id,e.event_id) ORDER BY 1"
        ).fetchall()
        events = reader.execute(
            "SELECT e.source_event_id,e.event_id,e.source_id,e.family,e.provenance,e.witness_class, "
            "json_extract(e.details_json,'$.coverage.coverage_id'),json_extract(e.details_json,'$.coverage.input_id'), "
            "json_extract(a.body_text,'$.fixture') FROM events e JOIN artifacts a ON "
            "(e.run_id,e.execution_id,e.payload_ref)=(a.run_id,a.execution_id,a.artifact_id) ORDER BY e.source_event_id"
        ).fetchall()
        assert reader.execute("SELECT count(*) FROM events").fetchone() == (len(events),)
        assert reader.execute("SELECT count(*) FROM artifacts").fetchone() == (len(events),)

    assert (late.state, late.reason, late_error, [(row[0], *row[4:7]) for row in populations_seen]) == (
        "committed", None, None, [("affected", "partial", "late_inputs", 0), ("healthy", "complete", None, 0)],
    )
    assert (live_losses, close_state, json.loads(policy)["capture_loss"]) == ({}, "clean", {})
    assert populations_seen == [
        (population, execution.execution_id, "fixture-source", "db", status, reason, 0, '["slot"]',
         f"{population}-terminal", "boundary_adapter")
        for population, status, reason in (("affected", "partial", "late_inputs"), ("healthy", "complete", None))
    ]
    assert events == [
        (name, witnesses[name].event_id, "fixture-source", "db", "observed", "boundary_adapter",
         populations[population].coverage_id, slot, name)
        for name, population, slot in sorted(occurrences)
    ]


def test_behavior_settled_deferred_storage_loss_is_visible_before_scenario_exit(tmp_path, monkeypatch):
    from evidattice import RecorderError, behavior
    from evidattice.behavior import BehaviorObservation, BehaviorProducer

    start, end = "2026-01-01T00:00:00+00:00", "2026-01-01T00:01:00+00:00"
    now = "2026-01-01T00:00:30+00:00"
    monkeypatch.setattr(behavior, "_now", lambda: now)
    source = tmp_path / "source.sqlite"
    fixtures = (
        ("affected-input", "affected", "accepted"),
        ("healthy-input", "healthy", "accepted"),
        ("affected-terminal", "affected", None),
        ("healthy-terminal", "healthy", None),
        ("failed-late", "affected", "late"),
    )
    with closing(sqlite3.connect(source)) as writer, writer:
        writer.execute("CREATE TABLE receipts (occurrence TEXT PRIMARY KEY, population TEXT, slot TEXT)")
        writer.executemany("INSERT INTO receipts VALUES (?,?,?)", fixtures)

    occurrence, populations = None, {}

    def observe():
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader:
            source_id, population, slot = reader.execute(
                "SELECT occurrence,population,slot FROM receipts WHERE occurrence=?", (occurrence,),
            ).fetchone()
        return BehaviorObservation(
            source_id, coverage=populations[population], input_id=slot, payload={"observed": source_id},
        )

    def read_coverage(path):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
            return reader.execute(
                "SELECT json_extract(population_json,'$.population'),status,loss_count,reason,completion_event_id "
                "FROM coverage ORDER BY 1"
            ).fetchall()

    producer = BehaviorProducer(
        "fixture-reader", "fixture-source", "db", "fixture.receipt", "checkout", mode="observe", observer=observe,
    )
    recording = tmp_path / "coverage.sqlite"
    backup = tmp_path / "before-scenario-exit.sqlite"
    blocked, release = Event(), Event()
    with BehaviorRecorder(recording, tier="T2", allow_fields=["payload"], producers=[producer]) as recorder:
        with recorder.scenario("checkout") as execution:
            persist = type(execution)._persist_source_event

            def pause_before_write(scenario, row, artifact, **kwargs):
                if row["source_event_id"] == "failed-late":
                    blocked.set()
                    assert release.wait(10)
                return persist(scenario, row, artifact, **kwargs)

            monkeypatch.setattr(type(execution), "_persist_source_event", pause_before_write)

            def emit(source_id, *, defer=False):
                nonlocal occurrence
                occurrence = source_id
                return execution.observe_event(producer, defer=defer)

            for population in ("affected", "healthy"):
                populations[population] = execution.declare_coverage(
                    source_id="fixture-source", family="db", population={"population": population},
                    predicate={"kind": "receipt"}, window_start=start, window_end=end,
                    terminal_barrier="sealed", expected_inputs=["accepted"],
                )
                emit(f"{population}-input")
            now = end
            terminal = {population: emit(f"{population}-terminal") for population in populations}
            execution.complete_coverage(populations["healthy"], witness=terminal["healthy"])

            with closing(sqlite3.connect(recording)) as fault, fault:
                fault.execute(
                    "CREATE TRIGGER inject_late_storage_failure AFTER INSERT ON events "
                    "WHEN NEW.source_event_id='failed-late' "
                    "BEGIN SELECT RAISE(ABORT, 'synthetic late SQLite failure'); END"
                )

            failed = emit("failed-late", defer=True)
            try:
                assert blocked.wait(5)
                assert failed.accepted and failed.state == "pending"
                execution.complete_coverage(populations["affected"], witness=terminal["affected"])
            finally:
                release.set()
            with pytest.raises(RecorderError, match="storage_error"):
                failed.result(5)
            assert failed.accepted and failed.state == "failed" and failed.reason == "storage_error"
            assert recorder.loss_counts == {"storage_error": 1}

            with (
                closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as reader,
                closing(sqlite3.connect(backup)) as destination,
            ):
                reader.backup(destination)
                assert destination.execute(
                    "SELECT r.close_state,s.ended_at FROM runs r JOIN scenario_executions s USING (run_id)"
                ).fetchall() == [("open", None)]

    expected_coverage = [
        ("affected", "partial", 1, "lost_inputs", terminal["affected"].event_id),
        ("healthy", "complete", 0, None, terminal["healthy"].event_id),
    ]
    assert read_coverage(recording) == expected_coverage
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        close_state, policy = reader.execute("SELECT close_state,policy_json FROM runs").fetchone()
        assert (close_state, json.loads(policy)["capture_loss"]) == ("incomplete", {"storage_error": 1})
    for path in (backup, recording):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
            assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
            assert reader.execute(
                "SELECT e.source_event_id,e.witness_class,a.body_text FROM events e "
                "JOIN artifacts a ON (e.run_id,e.execution_id,e.payload_ref)=(a.run_id,a.execution_id,a.artifact_id) "
                "ORDER BY 1"
            ).fetchall() == [
                (source_id, "boundary_adapter", json.dumps({"observed": source_id}, separators=(",", ":")))
                for source_id, _, _ in sorted(fixtures) if source_id != "failed-late"
            ]
            assert reader.execute("SELECT count(*) FROM events").fetchone() == (4,)
            assert reader.execute("SELECT count(*) FROM artifacts").fetchone() == (4,)
    assert read_coverage(backup) == expected_coverage


@pytest.mark.parametrize("during_completion", [True, False], ids=["during-write", "after-rollback"])
@pytest.mark.parametrize("outcome", ["event-first", "retry-first", "queue_items", "queue_bytes", "storage_error"])
def test_behavior_coverage_completion_rollback_preserves_concurrent_receipt(tmp_path, monkeypatch, during_completion, outcome):
    from evidattice import RecorderError, behavior
    from evidattice.behavior import BehaviorObservation, BehaviorProducer

    start, end = "2026-01-01T00:00:00+00:00", "2026-01-01T00:01:00+00:00"
    now = "2026-01-01T00:00:30+00:00"
    monkeypatch.setattr(behavior, "_now", lambda: now)
    source, recording, backup = (tmp_path / name for name in ("source.sqlite", "coverage.sqlite", "live-backup.sqlite"))
    occurrences = (
        ("affected-input", "affected", "slot"), ("healthy-input", "healthy", "slot"),
        ("affected-terminal", "affected", None), ("healthy-terminal", "healthy", None),
        ("affected-late", "affected", "slot"), ("holding", None, None),
    )
    with closing(sqlite3.connect(source)) as fixture, fixture:
        fixture.execute("CREATE TABLE receipts (occurrence TEXT PRIMARY KEY, population TEXT, slot TEXT)")
        fixture.executemany("INSERT INTO receipts VALUES (?, ?, ?)", occurrences)

    populations, requested = {}, None
    capacity = outcome in ("queue_items", "queue_bytes")
    limit = {"queue_items": {"max_pending_items": 1}, "queue_bytes": {"max_pending_bytes": 4096}}
    writable = outcome in ("event-first", "retry-first")

    def observe():
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader:
            occurrence, population, slot = reader.execute(
                "SELECT occurrence,population,slot FROM receipts WHERE occurrence=?", (requested,),
            ).fetchone()
        payload = {"fixture": occurrence}
        if outcome == "queue_bytes" and occurrence in ("holding", "affected-late"):
            payload["large"] = "x" * 2200
        return BehaviorObservation(occurrence, coverage=populations.get(population), input_id=slot, payload=payload)

    completion_writing, release_completion, writer_waiting, release_writer = Event(), Event(), Event(), Event()
    producer = BehaviorProducer("receipt-reader", "fixture-source", "db", "fixture.receipt", "ledger",
                                mode="observe", observer=observe)
    with BehaviorRecorder(recording, tier="T2", allow_fields=["payload"], producers=[producer],
                          **limit.get(outcome, {})) as recorder:
        with recorder.scenario("ledger") as execution:
            def emit(occurrence, *, defer=False):
                nonlocal requested
                requested = occurrence
                return execution.observe_event(producer, defer=defer)

            for population in ("affected", "healthy"):
                populations[population] = execution.declare_coverage(
                    source_id="fixture-source", family="db", population={"population": population},
                    predicate={"kind": "receipt"}, window_start=start, window_end=end,
                    terminal_barrier="sealed", expected_inputs=["slot"],
                )
            surviving = {name: emit(name) for name in ("affected-input", "healthy-input")}
            now = end
            surviving.update((name, emit(name)) for name in ("affected-terminal", "healthy-terminal"))
            execution.complete_coverage(populations["healthy"], witness=surviving["healthy-terminal"])
            now = "2026-01-01T00:01:01+00:00"
            affected = populations["affected"]
            witness = surviving["affected-terminal"]

            def fail_first_completion(coverage_id):
                if coverage_id != affected.coverage_id or completion_writing.is_set():
                    return 0
                completion_writing.set()
                if not release_completion.wait(10):
                    raise RuntimeError("the test did not release the failed completion")
                return 1

            # The AFTER trigger pauses a real, already modified transaction.
            # An independent reader must still see the old row until commit.
            connection = recorder._connection
            connection.create_function("fixture_fail_first_completion", 1, fail_first_completion)
            connection.execute(
                "CREATE TEMP TRIGGER rollback_completion AFTER UPDATE OF completion_event_id ON coverage "
                "WHEN NEW.completion_event_id IS NOT NULL AND fixture_fail_first_completion(NEW.coverage_id) "
                "BEGIN SELECT RAISE(ABORT, 'fixture completion rollback'); END"
            )
            if outcome == "storage_error":
                connection.execute(
                    "CREATE TEMP TRIGGER rollback_occurrence AFTER INSERT ON events "
                    "WHEN NEW.source_event_id='affected-late' "
                    "BEGIN SELECT RAISE(ABORT, 'fixture occurrence rollback'); END"
                )

            persist = execution._persist_source_event

            def before_transaction(row, *args, **kwargs):
                if row["source_event_id"] == ("holding" if capacity else "affected-late"):
                    writer_waiting.set()
                    assert release_writer.wait(10)
                return persist(row, *args, **kwargs)

            monkeypatch.setattr(execution, "_persist_source_event", before_transaction)
            receipt = None
            try:
                holding = emit("holding", defer=True) if capacity else None
                if holding is not None:
                    assert writer_waiting.wait(5)
                    assert holding.accepted and holding.state == "pending"
                with ThreadPoolExecutor(max_workers=1) as threads:
                    old_attempt = threads.submit(execution.complete_coverage, affected, witness=witness)
                    try:
                        assert completion_writing.wait(5)
                        with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as reader:
                            assert reader.execute(
                                "SELECT completion_event_id,status FROM coverage WHERE coverage_id=?",
                                (affected.coverage_id,),
                            ).fetchone() == (None, "unknown")
                        if during_completion:
                            receipt = emit("affected-late", defer=True)
                    finally:
                        release_completion.set()
                    with pytest.raises(sqlite3.IntegrityError, match="fixture completion rollback"):
                        old_attempt.result(5)
                with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as reader:
                    assert reader.execute(
                        "SELECT completion_event_id,status FROM coverage WHERE coverage_id=?",
                        (affected.coverage_id,),
                    ).fetchone() == (None, "unknown")
                if not during_completion:
                    receipt = emit("affected-late", defer=True)
                if capacity:
                    assert not receipt.accepted and receipt.state == "rejected" and receipt.reason == outcome
                else:
                    assert writer_waiting.wait(5)
                    assert receipt.accepted and receipt.state == "pending"

                if outcome != "event-first":
                    execution.complete_coverage(affected, witness=witness)
                    if not capacity:
                        assert receipt.state == "pending"
                        with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as reader:
                            assert reader.execute(
                                "SELECT completion_event_id FROM coverage WHERE coverage_id=?", (affected.coverage_id,),
                            ).fetchone() == (witness.event_id,)
                            assert reader.execute(
                                "SELECT count(*) FROM events WHERE source_event_id='affected-late'"
                            ).fetchone() == (0,)
                release_writer.set()
                if holding is not None:
                    surviving["holding"] = holding.result(5)
                if not capacity:
                    try:
                        surviving["affected-late"] = receipt.result(5)
                    except (RecorderError, ValueError):
                        pass
                if outcome == "event-first":
                    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as reader:
                        assert reader.execute(
                            "SELECT e.source_event_id,c.completion_event_id FROM events e JOIN coverage c ON "
                            "(e.run_id,e.execution_id)=(c.run_id,c.execution_id) AND c.coverage_id=? "
                            "WHERE e.source_event_id='affected-late'", (affected.coverage_id,),
                        ).fetchone() == ("affected-late", None)
                    execution.complete_coverage(affected, witness=witness)
                live_losses = recorder.loss_counts
                with (
                    closing(sqlite3.connect(recording.as_uri() + "?mode=ro", uri=True)) as reader,
                    closing(sqlite3.connect(backup)) as snapshot,
                ):
                    reader.backup(snapshot)
                    assert snapshot.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
            finally:
                release_writer.set()

    scoped_loss, reason = (0, "late_inputs") if writable else (1, "lost_inputs")
    failure_count = 2 if outcome == "storage_error" else 1
    expected_losses = {"storage_error": failure_count}
    if capacity:
        expected_losses[outcome] = 1
    expected_state = ("committed", None) if writable else ("rejected" if capacity else "failed", outcome)
    expected_occurrences = {"affected-input", "affected-terminal", "healthy-input", "healthy-terminal"}
    if capacity:
        expected_occurrences.add("holding")
    if writable:
        expected_occurrences.add("affected-late")
    readbacks = []
    for db in (backup, recording):
        assert not list(tmp_path.glob(db.name + "-*"))
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
            assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
            readbacks.append(reader.execute(
                "SELECT json_extract(c.population_json,'$.population'),c.status,c.loss_count,c.reason, "
                "c.execution_id,c.source_id,c.family,c.available_inputs_json,e.source_event_id,e.event_id,e.witness_class "
                "FROM coverage c JOIN events e ON (c.run_id,c.execution_id,c.completion_event_id)="
                "(e.run_id,e.execution_id,e.event_id) ORDER BY 1"
            ).fetchall())
            facts = reader.execute(
                "SELECT e.source_event_id,e.event_id,e.source_id,e.family,e.witness_class, "
                "json_extract(e.details_json,'$.coverage.coverage_id'),json_extract(a.body_text,'$.fixture') "
                "FROM events e JOIN artifacts a ON (e.run_id,e.execution_id,e.payload_ref)="
                "(a.run_id,a.execution_id,a.artifact_id) ORDER BY e.source_event_id"
            ).fetchall()
            assert reader.execute("SELECT count(*) FROM events").fetchone() == (len(facts),)
            assert reader.execute("SELECT count(*) FROM artifacts").fetchone() == (len(facts),)
            if db == recording:
                state, policy = reader.execute("SELECT close_state,policy_json FROM runs").fetchone()
                assert (state, json.loads(policy)["capture_loss"]) == ("incomplete", expected_losses)
        assert facts == [
            (name, surviving[name].event_id, "fixture-source", "db", "boundary_adapter",
             None if population is None else populations[population].coverage_id, name)
            for name, population, _ in sorted(occurrences) if name in surviving
        ]

    assert (receipt.state, receipt.reason, live_losses, [[row[:4] for row in rows] for rows in readbacks]) == (
        *expected_state, expected_losses, [[("affected", "partial", scoped_loss, reason), ("healthy", "complete", 0, None)]] * 2,
    )
    assert surviving.keys() == expected_occurrences
    assert readbacks == [[
        (population, status, loss, coverage_reason, execution.execution_id, "fixture-source", "db", '["slot"]',
         f"{population}-terminal", surviving[f"{population}-terminal"].event_id, "boundary_adapter")
        for population, status, loss, coverage_reason in (
            ("affected", "partial", scoped_loss, reason), ("healthy", "complete", 0, None),
        )
    ]] * 2


def _assert_behavior_startup_roundtrip(path):
    with BehaviorRecorder(path) as recorder:
        with recorder.scenario("startup") as execution:
            execution.measure("fixture-count", 42, value_type="int")
    assert not list(path.parent.glob(path.name + "-*"))
    copy_dir = path.parent / "main-only"
    copy_dir.mkdir()
    copied = copy_dir / "recording.sqlite"
    shutil.copyfile(path, copied)
    assert list(copy_dir.iterdir()) == [copied]
    with closing(sqlite3.connect(copied.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        assert reader.execute("PRAGMA application_id").fetchone() == (0x46524248,)
        assert reader.execute("PRAGMA user_version").fetchone() == (7,)
        assert reader.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert reader.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        assert reader.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]
        assert reader.execute(
            "SELECT value_type,typeof(value_int),value_int FROM measurements"
        ).fetchall() == [("int", "integer", 42)]


@pytest.mark.parametrize("capability", ["version", "json1", "foreign-keys", "wal"])
def test_behavior_startup_refuses_unavailable_capability_without_leaving_a_path(tmp_path, monkeypatch, capability):
    from evidattice import RecorderError

    # Exercise the real path, SQLite file and schema code while making just
    # the selected SQLite API behave like a build that omits the capability.
    real_connect = sqlite3.connect

    class LimitedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            command = "".join(sql.upper().split())
            if capability == "json1" and "JSON_VALID(" in command:
                raise sqlite3.OperationalError("no such function: json_valid")
            if capability == "foreign-keys" and command.startswith("PRAGMAFOREIGN_KEYS"):
                return super().execute("SELECT 1 WHERE 0")
            if capability == "wal" and command == "PRAGMAJOURNAL_MODE=WAL":
                return super().execute("PRAGMA journal_mode")
            return super().execute(sql, parameters)

    def limited_connect(*args, **kwargs):
        return real_connect(*args, **kwargs, factory=LimitedConnection)

    recording = tmp_path / "recording.sqlite"
    with monkeypatch.context() as fault:
        if capability == "version":
            fault.setattr(sqlite3, "sqlite_version_info", (3, 34, 1))
        else:
            fault.setattr(sqlite3, "connect", limited_connect)
        with pytest.raises(RecorderError) as raised:
            BehaviorRecorder(recording)
    assert str(raised.value) == "Behavior recording requires SQLite 3.35 or later with JSON1, foreign keys and local WAL."
    assert list(tmp_path.iterdir()) == []
    _assert_behavior_startup_roundtrip(recording)


def test_behavior_startup_supported_runtime_closes_main_file_only(tmp_path):
    _assert_behavior_startup_roundtrip(tmp_path / "recording.sqlite")


@pytest.mark.parametrize("owned", ["main", "wal", "shm"])
def test_behavior_startup_preserves_owned_main_or_sidecar(tmp_path, owned):
    recording = tmp_path / "recording.sqlite"
    if owned == "main":
        with BehaviorRecorder(recording) as recorder:
            with recorder.scenario("original") as execution:
                execution.measure("existing-count", 73, value_type="int")
    else:
        recording.with_name(recording.name + "-" + owned).write_bytes(b"synthetic caller-owned bytes\x00\xff")
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    with pytest.raises(FileExistsError):
        BehaviorRecorder(recording)
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before
