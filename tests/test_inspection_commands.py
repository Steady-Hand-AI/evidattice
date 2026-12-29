"""Installed evidattice/module/API parity, strict errors and exact-cardinality selection."""
from contextlib import closing
from decimal import Decimal
import importlib.metadata
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
from threading import Event, Thread

import pytest
import pytest_check as check

from evidattice import Recorder, inspect
from evidattice.behavior import BehaviorRecorder

from .recordings import behavior_recording, integration_recording


def _installed(cwd, *args):
    return subprocess.run(_argv("evidattice") + [str(arg) for arg in args], cwd=cwd,
                          capture_output=True, text=True, timeout=20, input="")


@pytest.mark.parametrize("command", [
    "runs",
    "check",
    "turns",
])
def test_directory_input_selects_one_file_for_each_reader(command_recording, command):
    path, symbols, cwd = command_recording
    folder = cwd / "recordings"
    folder.mkdir()
    selected = folder / "latest ? #.sqlite"
    shutil.copyfile(path, selected)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        artifact = connection.execute("SELECT prompt_ref FROM turns WHERE turn_id=?", (symbols["T1"],)).fetchone()[0]
    options = {
        "runs": [], "check": [], "turns": [], "explain": ["--turn", symbols["T1"]],
        "doctor": ["--json"], "payload": [artifact], "slice": [symbols["R0"]],
        "sql": ["SELECT count(*) FROM events"],
        "snapshot": [cwd / "directory-copy.sqlite"],
        "gate": ["--expect", "model,host,mcp", "--min-answer-occurrences", "1"],
    }
    result = _installed(cwd, command, folder, *options[command])
    expected_options = [cwd / "explicit-copy.sqlite"] if command == "snapshot" else options[command]
    explicit = _installed(cwd, command, selected, *expected_options)
    assert result.returncode == explicit.returncode, (result, explicit)
    assert result.stderr == "Selected recording: " + json.dumps(str(selected.resolve())) + "\n"
    assert explicit.stderr == ""
    observed, expected = json.loads(result.stdout), json.loads(explicit.stdout)
    if command == "snapshot":
        assert observed["ok"] and expected["ok"]
        assert observed["data"].pop("output_path") == str((cwd / "directory-copy.sqlite").resolve())
        expected["data"].pop("output_path")
    assert observed == expected


def test_directory_order_uses_db_and_wal_mtime_then_name(command_recording):
    path, _, cwd = command_recording
    folder = cwd / "recordings"
    folder.mkdir()
    older, newer = (folder / name for name in ("a.sqlite", "b.sqlite"))
    for file, seconds in ((older, 100), (newer, 200)):
        shutil.copyfile(path, file)
        os.utime(file, (seconds, seconds))
    wal = folder / "a.sqlite-wal"
    wal.touch()
    shm = folder / "b.sqlite-shm"
    shm.touch()
    os.utime(shm, (600, 600))
    # A symlink to a newer file and a directory ending in .sqlite are ineligible.
    (folder / "z.sqlite").symlink_to(path)
    (folder / "directory.sqlite").mkdir()
    for seconds, selected in ((300, older), (200, newer)):
        os.utime(wal, (seconds, seconds))
        result = _installed(cwd, "runs", folder)
        assert result.returncode == 0, result
        assert result.stderr == "Selected recording: " + json.dumps(str(selected.resolve())) + "\n"


def test_directory_errors_do_not_fall_back_or_select_mcp_and_snapshot_output(command_recording):
    path, _, cwd = command_recording
    folder = cwd / "recordings"
    folder.mkdir()
    empty = _installed(cwd, "runs", folder)
    assert empty.returncode == 3 and json.loads(empty.stdout)["error"]["reason"] == "no_recordings"
    usable = folder / "usable.sqlite"
    shutil.copyfile(path, usable)
    os.utime(usable, (100, 100))
    invalid = folder / "broken.sqlite"
    invalid.write_bytes(b"not a recording")
    result = _installed(cwd, "runs", folder)
    assert result.returncode == 3 and not json.loads(result.stdout)["ok"]
    assert str(invalid.resolve()) in result.stderr
    mcp = _installed(cwd, "mcp", folder)
    assert mcp.returncode != 0 and not mcp.stdout
    assert "Selected recording" not in mcp.stderr
    refused = _installed(cwd, "snapshot", path, folder)
    assert not json.loads(refused.stdout)["ok"] and refused.stderr == ""
    assert {p.name for p in folder.iterdir()} == {"usable.sqlite", "broken.sqlite"}


def test_directory_skips_only_verified_behavior_files(command_recording):
    path, _, cwd = command_recording
    directory = cwd / "profile-directory"
    directory.mkdir()
    behavior = behavior_recording(directory / "behavior.sqlite")
    os.utime(behavior, (200, 200))
    pure = _installed(cwd, "runs", directory)
    assert pure.returncode == 3 and pure.stderr == ""
    error = json.loads(pure.stdout)["error"]
    assert (error["code"], error["reason"]) == ("incompatible_profile", "no_legacy_recordings")

    legacy = directory / "older legacy.sqlite"
    shutil.copyfile(path, legacy)
    os.utime(legacy, (100, 100))
    mixed = _installed(cwd, "runs", directory)
    assert mixed.returncode == 0
    assert mixed.stderr == "Selected recording: " + json.dumps(str(legacy.resolve())) + "\n"
    assert json.loads(mixed.stdout) == inspect.runs(legacy)

    newest = directory / "invalid.sqlite"
    shutil.copyfile(path, newest)
    with closing(sqlite3.connect(newest)) as connection:
        connection.executescript("PRAGMA application_id = 0x46524248; PRAGMA user_version = 7;")
    os.utime(newest, (300, 300))
    for code in ("incompatible_schema", "recording_unreadable"):
        result = _installed(cwd, "runs", directory)
        assert result.returncode == 3
        assert result.stderr == "Selected recording: " + json.dumps(str(newest.resolve())) + "\n"
        refused = json.loads(result.stdout)
        assert refused["ok"] is False and refused["data"] is None and refused["error"]["code"] == code
        newest.write_bytes(b"not a database")


@pytest.mark.parametrize("live_wal", [False, True], ids=["portable", "live-wal"])
def test_directory_refuses_damaged_behavior_recording(tmp_path, live_wal):
    cwd = (tmp_path / "outside-checkout").resolve()
    cwd.mkdir()
    directory = cwd / "recordings"
    directory.mkdir()
    behavior = behavior_recording(directory / "newer-behavior.sqlite")
    selected_behavior = "Selected recording: " + json.dumps(str(behavior)) + "\n"
    execution = (
        "INSERT INTO scenario_executions (run_id, execution_id, scenario_id, scenario_version, started_at) "
        "VALUES (?, ?, 'demo', '1', '2026-01-01T00:00:00Z')"
    )
    with closing(sqlite3.connect(behavior)) as writer:
        writer.execute("PRAGMA foreign_keys = ON")
        writer.execute(
            "INSERT INTO runs (run_id, project_id, suite_id, build_id, started_at) "
            "VALUES ('present', 'project', 'suite', 'build', '2026-01-01T00:00:00Z')"
        )
        writer.execute(execution, ("present", "healthy"))
        writer.commit()
        assert writer.execute("PRAGMA foreign_key_check").fetchall() == []
        os.utime(behavior, (300, 300))

        pure = _installed(cwd, "gate", directory)
        assert pure.returncode == 3 and pure.stderr == ""
        assert json.loads(pure.stdout)["error"]["reason"] == "no_legacy_recordings"

        demo = _installed(cwd, "demo", "--output-dir", cwd)
        assert demo.returncode == 0, demo
        faithful = cwd / "evidattice-demo.sqlite"
        assert faithful.is_file()
        legacy = directory / "older-legacy.sqlite"
        shutil.copyfile(faithful, legacy)
        os.utime(legacy, (200, 200))
        direct_gate = _installed(cwd, "gate", legacy)
        healthy_gate = _installed(cwd, "gate", directory)
        assert direct_gate.returncode == healthy_gate.returncode == 0
        assert healthy_gate.stderr == "Selected recording: " + json.dumps(str(legacy)) + "\n"
        assert json.loads(healthy_gate.stdout) == json.loads(direct_gate.stdout)
        assert json.loads(healthy_gate.stdout)["data"]["status"] == "pass"
        healthy_copy = cwd / "healthy-copy.sqlite"
        healthy_snapshot = _installed(cwd, "snapshot", directory, healthy_copy)
        assert healthy_snapshot.returncode == 0 and healthy_snapshot.stderr == healthy_gate.stderr
        assert inspect.runs(healthy_copy)["data"] == inspect.runs(legacy)["data"]

        if live_wal:
            assert writer.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
            writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("PRAGMA foreign_keys = OFF")
        writer.execute(execution, ("missing", "damaged"))
        writer.commit()
        assert writer.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
        assert writer.execute("PRAGMA foreign_key_check").fetchall() == [("scenario_executions", 2, "runs", 0)]

        source_files = [behavior]
        if live_wal:
            wal = behavior.with_name(behavior.name + "-wal")
            assert wal.is_file()
            source_files.append(wal)
            os.utime(behavior, (100, 100))
            os.utime(wal, (300, 300))
            # The committed orphan is visible through the live WAL only. The
            # main file by itself would still look like a healthy recording.
            with closing(sqlite3.connect(behavior.as_uri() + "?mode=ro&immutable=1", uri=True)) as main:
                assert main.execute("PRAGMA foreign_key_check").fetchall() == []
        else:
            os.utime(behavior, (300, 300))
        original = [path.read_bytes() for path in source_files]
        failure = inspect.runs(behavior)
        destination = cwd / "refused.sqlite"
        for source, selected, remove_legacy in (
            (directory, selected_behavior, False),
            (behavior, "", False),
            (directory, selected_behavior, True),
        ):
            if remove_legacy:
                legacy.unlink()
            gate = _installed(cwd, "gate", source)
            snapshot = _installed(cwd, "snapshot", source, destination)
            for process in (gate, snapshot):
                assert process.returncode == 3 and process.stderr == selected, process
                result = json.loads(process.stdout)
                assert result["ok"] is False and result["data"] is None and result["scope"] == {}
                assert result["error"] == failure["error"]
            assert not list(cwd.glob("refused.sqlite*")) and not list(cwd.glob(".evidattice-snapshot-*"))
        assert failure["ok"] is False and failure["data"] is None
        assert (failure["error"]["code"], failure["error"]["reason"]) == (
            "recording_unreadable", "storage_failure",
        )
        assert [path.read_bytes() for path in source_files] == original


@pytest.mark.parametrize("live_wal", [False, True], ids=["portable", "live-wal"])
@pytest.mark.parametrize(("mutation", "changed_fact"), [
    pytest.param("UPDATE measurements SET value_int = -1", (-1, "items"), id="negative-count"),
    pytest.param("UPDATE metric_definitions SET unit = 'seconds'", (2**53 + 1, "seconds"), id="stale-definition"),
])
def test_directory_refuses_invalid_typed_behavior(tmp_path, live_wal, mutation, changed_fact):
    cwd = tmp_path.resolve()
    directory = cwd / "recordings"
    directory.mkdir()
    original = cwd / "producer.sqlite"
    with BehaviorRecorder(original, project_id="project", suite_id="suite", build_id="build") as recorder:
        with recorder.scenario("inventory", version="1") as execution:
            execution.measure("packages", 2**53 + 1, value_type="int", scale="count", unit="items")

    behavior = directory / "newer-behavior.sqlite"
    shutil.copyfile(original, behavior)
    os.utime(behavior, (300, 300))
    assert inspect.runs(original)["error"]["code"] == "incompatible_profile"

    pure_output = cwd / "behavior-copy.sqlite"
    for args in (("gate", directory), ("snapshot", directory, pure_output)):
        result = _installed(cwd, *args)
        assert result.returncode == 3 and result.stderr == "", result
        assert json.loads(result.stdout)["error"]["reason"] == "no_legacy_recordings"
    assert not pure_output.exists()

    demo = _installed(cwd, "demo", "--output-dir", cwd)
    assert demo.returncode == 0, demo
    faithful = cwd / "evidattice-demo.sqlite"
    assert faithful.is_file()
    legacy = directory / "older-legacy.sqlite"
    shutil.copyfile(faithful, legacy)
    os.utime(legacy, (200, 200))
    selected_legacy = "Selected recording: " + json.dumps(str(legacy)) + "\n"
    healthy_gate = _installed(cwd, "gate", directory)
    assert healthy_gate.returncode == 0 and healthy_gate.stderr == selected_legacy, healthy_gate
    assert json.loads(healthy_gate.stdout)["data"]["status"] == "pass"
    healthy_copy = cwd / "healthy-copy.sqlite"
    healthy_snapshot = _installed(cwd, "snapshot", directory, healthy_copy)
    assert healthy_snapshot.returncode == 0 and healthy_snapshot.stderr == selected_legacy, healthy_snapshot
    assert inspect.runs(healthy_copy)["data"] == inspect.runs(legacy)["data"]

    read_fact = (
        "SELECT m.value_int, d.unit FROM measurements AS m "
        "JOIN metric_definitions AS d USING (definition_id)"
    )
    with closing(sqlite3.connect(behavior)) as writer:
        writer.execute("PRAGMA foreign_keys = ON")
        assert writer.execute(read_fact).fetchall() == [(2**53 + 1, "items")]
        if live_wal:
            assert writer.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
            writer.execute("PRAGMA wal_autocheckpoint = 0")
        assert writer.execute(mutation).rowcount == 1
        writer.commit()
        assert writer.execute(read_fact).fetchall() == [changed_fact]
        assert writer.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
        assert writer.execute("PRAGMA foreign_key_check").fetchall() == []

        source_files = [behavior]
        if live_wal:
            wal = behavior.with_name(behavior.name + "-wal")
            assert wal.is_file() and wal.stat().st_size > 0
            source_files.append(wal)
            os.utime(behavior, (100, 100))
            os.utime(wal, (300, 300))
            # The older main file remains healthy. The committed WAL both ranks
            # this recording ahead of the v6 file and exposes the bad fact.
            with closing(sqlite3.connect(behavior.as_uri() + "?mode=ro&immutable=1", uri=True)) as main:
                assert main.execute(read_fact).fetchall() == [(2**53 + 1, "items")]
        else:
            os.utime(behavior, (300, 300))
        recorded_bytes = [path.read_bytes() for path in source_files]
        legacy_bytes = legacy.read_bytes()
        failure = inspect.runs(behavior)
        selected_behavior = "Selected recording: " + json.dumps(str(behavior)) + "\n"
        for label, source, selected in (
            ("explicit", behavior, ""),
            ("mixed", directory, selected_behavior),
            ("only", directory, selected_behavior),
        ):
            if label == "only":
                assert legacy.read_bytes() == legacy_bytes
                legacy.unlink()
            destination = cwd / f"refused-{label}.sqlite"
            for args in (("gate", source), ("snapshot", source, destination)):
                process = _installed(cwd, *args)
                result = json.loads(process.stdout)
                diagnostic = f"{label} {args[0]}: exit={process.returncode}, stderr={process.stderr!r}"
                check.equal(process.returncode, 3, msg=diagnostic)
                check.equal(process.stderr, selected, msg=diagnostic)
                check.equal((result["ok"], result["scope"], result["data"]), (False, {}, None), msg=diagnostic)
                check.equal(result["error"], failure["error"], msg=diagnostic)
            check.is_false(any(cwd.glob(f"{destination.name}*")), msg=f"{label} published a destination or sidecar")
            check.is_false(any(cwd.glob(".evidattice-snapshot-*")), msg=f"{label} left a staging directory")
        assert failure["ok"] is False and failure["data"] is None
        assert (failure["error"]["code"], failure["error"]["reason"]) == ("recording_unreadable", "storage_failure")
        assert [path.read_bytes() for path in source_files] == recorded_bytes


@pytest.mark.parametrize("live_wal", [False, True], ids=["portable", "live-wal"])
@pytest.mark.parametrize("mutation, changed_fact", [
    pytest.param(
        "UPDATE measurements SET censor_lower_text='0.050' WHERE status='censored'",
        ("0.050", "primary"), id="noncanonical-bound",
    ),
    pytest.param(
        "UPDATE measurements SET censor_event_id=("
        "SELECT event_id FROM events WHERE kind='function.timeout' AND json_extract(details_json, '$.name')='other'"
        ") WHERE status='censored'",
        ("0.05", "other"), id="different-cutoff-same-execution",
    ),
])
def test_directory_refuses_invalid_censored_duration(tmp_path, live_wal, mutation, changed_fact):
    cwd = tmp_path.resolve()
    directory = cwd / "recordings"
    directory.mkdir()
    behavior = directory / "newer-behavior.sqlite"
    with BehaviorRecorder(behavior) as recorder:
        with recorder.scenario("bounded local waits") as scenario:
            with scenario.wait("primary") as wait:
                assert Event().wait(0.05) is False
                wait.cutoff("timeout", unfinished=True)
            scenario.measure_censored("completion", Decimal("0.05"), value_type="decimal",
                                      unit="s", inclusive=False, reason="result was still pending", cutoff=wait)
            with scenario.wait("other") as other:
                assert Event().wait(0.001) is False
                other.cutoff("timeout", unfinished=True)

    os.utime(behavior, (300, 300))
    assert inspect.runs(behavior)["error"]["code"] == "incompatible_profile"
    pure = _installed(cwd, "gate", directory)
    assert pure.returncode == 3 and pure.stderr == "", pure
    assert json.loads(pure.stdout)["error"]["reason"] == "no_legacy_recordings"

    demo = _installed(cwd, "demo", "--output-dir", cwd)
    assert demo.returncode == 0, demo
    passing = cwd / "evidattice-demo.sqlite"
    assert passing.is_file()
    legacy = directory / "older-legacy.sqlite"
    shutil.copyfile(passing, legacy)
    os.utime(legacy, (200, 200))
    selected_legacy = "Selected recording: " + json.dumps(str(legacy)) + "\n"
    healthy_gate = _installed(cwd, "gate", directory)
    assert healthy_gate.returncode == 0 and healthy_gate.stderr == selected_legacy, healthy_gate
    assert json.loads(healthy_gate.stdout)["data"]["status"] == "pass"
    healthy_output = cwd / "healthy.sqlite"
    healthy_snapshot = _installed(cwd, "snapshot", directory, healthy_output)
    assert healthy_snapshot.returncode == 0 and healthy_snapshot.stderr == selected_legacy, healthy_snapshot
    assert inspect.runs(healthy_output)["data"] == inspect.runs(legacy)["data"]

    fact_query = (
        "SELECT m.censor_lower_text, json_extract(e.details_json, '$.name') FROM measurements m "
        "JOIN events e ON (m.run_id,m.execution_id,m.censor_event_id,m.censor_source_id)="
        "(e.run_id,e.execution_id,e.event_id,e.source_id) WHERE m.status='censored'"
    )
    with closing(sqlite3.connect(behavior)) as writer:
        writer.execute("PRAGMA foreign_keys = ON")
        assert writer.execute(fact_query).fetchall() == [("0.05", "primary")]
        if live_wal:
            assert writer.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
            writer.execute("PRAGMA wal_autocheckpoint = 0")
        assert writer.execute(mutation).rowcount == 1
        writer.commit()
        assert writer.execute(fact_query).fetchall() == [changed_fact]
        assert writer.execute("PRAGMA quick_check(1)").fetchone() == ("ok",)
        assert writer.execute("PRAGMA foreign_key_check").fetchall() == []

        source_files = [behavior]
        if live_wal:
            wal = behavior.with_name(behavior.name + "-wal")
            assert wal.stat().st_size > 0
            source_files.append(wal)
            os.utime(behavior, (100, 100))
            os.utime(wal, (300, 300))
            with closing(sqlite3.connect(behavior.as_uri() + "?mode=ro&immutable=1", uri=True)) as main:
                assert main.execute(fact_query).fetchall() == [("0.05", "primary")]
        else:
            os.utime(behavior, (300, 300))

        before = [path.read_bytes() for path in source_files]
        legacy_before = legacy.read_bytes()
        failure = inspect.runs(behavior)
        assert failure["ok"] is False and failure["data"] is None
        assert failure["error"]["code"] == "recording_unreadable"
        selected_behavior = "Selected recording: " + json.dumps(str(behavior)) + "\n"
        for label, source, selected in (
            ("explicit", behavior, ""),
            ("mixed", directory, selected_behavior),
            ("only", directory, selected_behavior),
        ):
            if label == "only":
                assert legacy.read_bytes() == legacy_before
                legacy.unlink()
            output = cwd / f"refused-{label}.sqlite"
            for args in (("gate", source), ("snapshot", source, output)):
                process = _installed(cwd, *args)
                assert process.returncode == 3 and process.stderr == selected, (label, process)
                refused = json.loads(process.stdout)
                assert (refused["ok"], refused["scope"], refused["data"]) == (False, {}, None)
                assert refused["error"] == failure["error"]
            assert not list(cwd.glob(f"{output.name}*"))
            assert not list(cwd.glob(".evidattice-snapshot-*"))
        assert [path.read_bytes() for path in source_files] == before


def _legacy_next_to_live_wait(cwd, directory):
    demo = _installed(cwd, "demo", "--output-dir", cwd)
    assert demo.returncode == 0, demo
    passing = cwd / "evidattice-demo.sqlite"
    assert passing.is_file()
    legacy = directory / "older-legacy.sqlite"
    shutil.copyfile(passing, legacy)
    os.utime(legacy, (200, 200))
    return legacy


@pytest.fixture
def unfinished_worker():
    started, release, completed = Event(), Event(), Event()

    def work():
        started.set()
        release.wait()
        completed.set()

    worker = Thread(target=work)
    worker.start()
    try:
        assert started.wait(5)
        yield completed
    finally:
        release.set()
        worker.join()


def test_live_censored_directory_selects_legacy_and_retained_backup_stays_healthy(tmp_path, unfinished_worker):
    cwd = tmp_path.resolve()
    directory = cwd / "recordings"
    directory.mkdir()
    legacy = _legacy_next_to_live_wait(cwd, directory)
    behavior = directory / "newer-behavior.sqlite"
    retained = cwd / "retained-pending.sqlite"
    pending_output = cwd / "pending-selected.sqlite"
    finished_output = cwd / "finished-selected.sqlite"
    value_query = (
        "SELECT value_int,value_real,value_text,censor_lower_text,censor_inclusive,reason "
        "FROM measurements WHERE status='censored'"
    )
    outcome_query = "SELECT native_outcome, elapsed_ns FROM operations"

    with BehaviorRecorder(behavior) as recorder, recorder.scenario("live readback") as scenario:
        with scenario.wait("pending work") as wait:
            completed = unfinished_worker.wait(0.01)
            assert completed is False
            wait.cutoff("timeout", unfinished=True)
            scenario.measure_censored("completion", Decimal("0.01"), value_type="decimal",
                                      unit="s", inclusive=True, reason="still pending", cutoff=wait)

            wal = behavior.with_name(behavior.name + "-wal")
            assert wal.stat().st_mtime_ns > legacy.stat().st_mtime_ns and wal.stat().st_size > 0
            with closing(sqlite3.connect(behavior.as_uri() + "?mode=ro", uri=True)) as observer:
                pending_bound = observer.execute(value_query).fetchall()
                pending_outcome, = observer.execute(outcome_query).fetchall()
                with closing(sqlite3.connect(retained)) as backup:
                    observer.backup(backup)
            pending_profile = inspect.runs(behavior)
            pending_gate = _installed(cwd, "gate", directory)
            pending_snapshot = _installed(cwd, "snapshot", directory, pending_output)

        with closing(sqlite3.connect(behavior.as_uri() + "?mode=ro", uri=True)) as observer:
            finished_bound = observer.execute(value_query).fetchall()
            finished_outcome, = observer.execute(outcome_query).fetchall()
        finished_profile = inspect.runs(behavior)
        finished_gate = _installed(cwd, "gate", directory)
        finished_snapshot = _installed(cwd, "snapshot", directory, finished_output)

    with closing(sqlite3.connect(retained.as_uri() + "?mode=ro", uri=True)) as observer:
        backed_up_bound = observer.execute(value_query).fetchall()
        backed_up_outcomes = observer.execute(outcome_query).fetchall()
        assert observer.execute("PRAGMA foreign_key_check").fetchall() == []
    assert pending_bound == finished_bound == backed_up_bound == [(None, None, None, "0.01", 1, "cutoff_observed")]
    assert pending_outcome[0] is None and backed_up_outcomes == [pending_outcome]
    assert finished_outcome[0] == "returned" and type(finished_outcome[1]) is int and finished_outcome[1] >= 10_000_000
    assert completed is False

    selected = "Selected recording: " + json.dumps(str(legacy)) + "\n"
    expected_runs = inspect.runs(legacy)["data"]
    check.equal(pending_outcome[1], finished_outcome[1], msg="elapsed already recorded at cutoff")
    for label, profile in (("pending", pending_profile), ("finished", finished_profile),
                           ("retained", inspect.runs(retained))):
        check.equal((profile["error"]["code"], profile["data"]), ("incompatible_profile", None), msg=label)
    for label, gate, snapshot, output in (
        ("pending", pending_gate, pending_snapshot, pending_output),
        ("finished", finished_gate, finished_snapshot, finished_output),
    ):
        check.equal((gate.returncode, gate.stderr), (0, selected), msg=f"{label} gate: {gate}")
        check.equal((snapshot.returncode, snapshot.stderr), (0, selected), msg=f"{label} snapshot: {snapshot}")
        envelope = json.loads(gate.stdout)
        check.equal((envelope.get("data") or {}).get("status"), "pass", msg=f"{label} gate verdict")
        check.is_true(output.is_file(), msg=f"{label} legacy snapshot")
        if output.is_file():
            check.equal(inspect.runs(output)["data"], expected_runs, msg=f"{label} snapshotted run")


@pytest.mark.parametrize("mutation", [
    pytest.param(
        "UPDATE measurements SET (censor_event_id,witness_event_id)="
        "(SELECT end_event_id,end_event_id FROM operations WHERE status='returned') "
        "WHERE status='censored'", id="unrelated-event",
    ),
    pytest.param(
        "UPDATE events SET details_json=json_remove(details_json, '$.unfinished') WHERE kind='function.timeout'",
        id="unknown-progress",
    ),
    pytest.param("UPDATE measurements SET censor_lower_text='0.010' WHERE status='censored'", id="noncanonical-bound"),
])
def test_live_censored_directory_refuses_malformed_pending_witness_or_bound(tmp_path, unfinished_worker, mutation):
    cwd = tmp_path.resolve()
    directory = cwd / "recordings"
    directory.mkdir()
    legacy = _legacy_next_to_live_wait(cwd, directory)
    behavior = directory / "newer-behavior.sqlite"
    output = cwd / "refused.sqlite"

    with BehaviorRecorder(behavior) as recorder, recorder.scenario("live damaged control") as scenario:
        with scenario.operation("unrelated completed work"):
            pass
        with scenario.wait("pending work") as wait:
            assert unfinished_worker.wait(0.01) is False
            wait.cutoff("timeout", unfinished=True)
            scenario.measure_censored("completion", Decimal("0.01"), value_type="decimal",
                                      unit="s", inclusive=True, reason="still pending", cutoff=wait)
            check.equal(inspect.runs(behavior)["error"]["code"], "incompatible_profile", msg="healthy live neighbor")

            with closing(sqlite3.connect(behavior)) as editor:
                editor.execute("PRAGMA foreign_keys=ON")
                assert editor.execute("PRAGMA journal_mode").fetchone() == ("wal",)
                editor.execute("PRAGMA wal_autocheckpoint=0")
                assert editor.execute(mutation).rowcount == 1
                editor.commit()
                assert editor.execute("PRAGMA quick_check(1)").fetchall() == [("ok",)]
                assert editor.execute("PRAGMA foreign_key_check").fetchall() == []
                wal = behavior.with_name(behavior.name + "-wal")
                assert wal.stat().st_mtime_ns > legacy.stat().st_mtime_ns and wal.stat().st_size > 0
                before = {path: path.read_bytes() for path in (behavior, wal, legacy)}
                failure = inspect.runs(behavior)
                selected = "Selected recording: " + json.dumps(str(behavior)) + "\n"
                assert (failure["ok"], failure["data"], failure["error"]["code"]) == (
                    False, None, "recording_unreadable",
                )
                for args in (("gate", directory), ("snapshot", directory, output)):
                    process = _installed(cwd, *args)
                    assert (process.returncode, process.stderr) == (3, selected), process
                    envelope = json.loads(process.stdout)
                    assert (envelope["ok"], envelope["data"], envelope["error"]) == (False, None, failure["error"])
                assert not list(cwd.glob("refused.sqlite*")) and not list(cwd.glob(".evidattice-snapshot-*"))
                assert {path: path.read_bytes() for path in before} == before


@pytest.fixture
def two_directory_cutoffs(tmp_path, unfinished_worker):
    cwd = tmp_path.resolve()
    directory = cwd / "recordings"
    directory.mkdir()
    legacy = _legacy_next_to_live_wait(cwd, directory)
    behavior = directory / "newer-behavior.sqlite"
    # The class name exceeds the recorder's retention limit.
    error_type = type("Unretained" * 64, (Exception,), {})
    error = error_type()
    with BehaviorRecorder(behavior) as recorder, recorder.scenario("two witnessed cutoffs") as scenario:
        with scenario.wait("measured return") as wait:
            assert unfinished_worker.wait(0.01) is False
            wait.cutoff("timeout", unfinished=True)
            scenario.measure_censored("completion", Decimal("0.01"), value_type="decimal",
                                      unit="s", inclusive=True, reason="still pending", cutoff=wait)
        with pytest.raises(error_type) as raised:
            with scenario.wait("unmeasured exception") as wait:
                assert unfinished_worker.wait(0.01) is False
                wait.cutoff("deadline", unfinished=True)
                raise error
        assert raised.value is error
    return directory, legacy, behavior


def test_directory_selects_v6_beside_valid_cutoff_exception_without_class(two_directory_cutoffs):
    directory, legacy, behavior = two_directory_cutoffs
    with closing(sqlite3.connect(behavior.as_uri() + "?mode=ro", uri=True)) as reader:
        assert reader.execute("SELECT native_outcome, exception_type FROM operations ORDER BY rowid").fetchall() == [
            ("returned", None), ("exception", None),
        ]
        assert reader.execute("SELECT count(*) FROM measurements").fetchone() == (1,)
    assert inspect.runs(behavior)["error"]["code"] == "incompatible_profile"
    selected = "Selected recording: " + json.dumps(str(legacy)) + "\n"
    gate = _installed(directory.parent, "gate", directory)
    assert (gate.returncode, gate.stderr) == (0, selected), gate
    assert json.loads(gate.stdout)["data"]["status"] == "pass"
    destination = directory.parent / "selected.sqlite"
    snapshot = _installed(directory.parent, "snapshot", directory, destination)
    assert (snapshot.returncode, snapshot.stderr) == (0, selected), snapshot
    assert inspect.runs(destination)["data"] == inspect.runs(legacy)["data"]


@pytest.mark.parametrize("live_wal", [False, True], ids=["portable", "live-wal"])
@pytest.mark.parametrize(("cutoff_event", "outcome", "exception_type", "close_state"), [
    pytest.param("function.timeout", None, None, "clean", id="measured-clean-pending"),
    pytest.param("function.deadline", None, None, "clean", id="second-unmeasured-clean-pending"),
    pytest.param("function.deadline", "returned", "TimeoutError", "clean", id="unmeasured-return-with-class"),
    pytest.param("function.deadline", "unknown", None, "clean", id="unmeasured-unknown-outcome"),
    pytest.param("function.deadline", None, "TimeoutError", "incomplete", id="unmeasured-pending-with-class"),
])
def test_directory_refuses_invalid_cutoff_native_outcome(two_directory_cutoffs, live_wal, cutoff_event,
                                                      outcome, exception_type, close_state):
    directory, legacy, behavior = two_directory_cutoffs
    with closing(sqlite3.connect(behavior)) as editor:
        editor.execute("PRAGMA foreign_keys=ON")
        if live_wal:
            assert editor.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            editor.execute("PRAGMA wal_autocheckpoint=0")
        editor.execute("UPDATE runs SET close_state=?", (close_state,))
        changed = editor.execute(
            "UPDATE operations SET native_outcome=?,exception_type=? WHERE end_event_id IN "
            "(SELECT event_id FROM events WHERE kind=?)", (outcome, exception_type, cutoff_event),
        )
        assert changed.rowcount == 1
        editor.commit()
        _assert_directory_refuses_cutoff(editor, directory, legacy, behavior, live_wal)


def _assert_directory_refuses_cutoff(editor, directory, legacy, behavior, live_wal):
    cwd = directory.parent
    destination = cwd / "refused.sqlite"
    assert editor.execute("PRAGMA quick_check(1)").fetchall() == [("ok",)]
    assert editor.execute("PRAGMA foreign_key_check").fetchall() == []
    sources = [legacy, behavior]
    if live_wal:
        wal = behavior.with_name(behavior.name + "-wal")
        assert wal.stat().st_size > 0 and wal.stat().st_mtime_ns > legacy.stat().st_mtime_ns
        sources.append(wal)
    before = {path: path.read_bytes() for path in sources}
    explicit = inspect.runs(behavior)
    gate = _installed(cwd, "gate", directory)
    snapshot = _installed(cwd, "snapshot", directory, destination)
    check.equal((explicit["ok"], explicit["data"], explicit["error"]["code"]),
                (False, None, "recording_unreadable"), msg=f"explicit: {explicit}")
    selected = "Selected recording: " + json.dumps(str(behavior)) + "\n"
    for result in (gate, snapshot):
        envelope = json.loads(result.stdout)
        data = envelope["data"]
        summary = (result.args[1], result.returncode, result.stderr, (data or {}).get("status"))
        check.equal((result.returncode, result.stderr), (3, selected), msg=str(summary))
        check.equal((envelope["ok"], data is None, envelope["error"]),
                    (False, True, explicit["error"]), msg=str(summary))
    outputs = list(cwd.glob("refused.sqlite*")) + list(cwd.glob(".evidattice-snapshot-*"))
    check.equal(outputs, [])
    assert {path: path.read_bytes() for path in sources} == before


@pytest.mark.parametrize("live_wal", [False, True], ids=["portable", "live-wal"])
@pytest.mark.parametrize("change", [
    pytest.param("UPDATE operations SET status='returned' WHERE end_event_id=:deadline", id="relabeled"),
    pytest.param("UPDATE operations SET status='returned',native_outcome=NULL WHERE end_event_id=:deadline",
                 id="relabeled-without-outcome"),
    pytest.param("UPDATE events SET kind='function.exception' WHERE event_id=:deadline",
                 id="timeout-operation-without-cutoff"),
    pytest.param("UPDATE events SET details_json=json_set(details_json,'$.operation_id','unknown-wait') "
                 "WHERE event_id=:deadline", id="cutoff-with-unrecorded-owner"),
    pytest.param("UPDATE operations SET end_event_id=:timeout WHERE end_event_id=:deadline",
                 id="borrowed-cutoff-endpoint"),
])
def test_directory_refuses_inconsistent_cutoff_operation_endpoint(two_directory_cutoffs, live_wal, change):
    directory, legacy, behavior = two_directory_cutoffs
    with closing(sqlite3.connect(behavior)) as editor:
        editor.execute("PRAGMA foreign_keys=ON")
        if live_wal:
            assert editor.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            editor.execute("PRAGMA wal_autocheckpoint=0")
        endpoints = {kind.removeprefix("function."): event_id for kind, event_id in editor.execute(
            "SELECT kind,event_id FROM events WHERE kind IN ('function.timeout','function.deadline')"
        )}
        assert endpoints.keys() == {"timeout", "deadline"}
        assert editor.execute("SELECT count(*) FROM measurements WHERE censor_event_id=:deadline",
                              endpoints).fetchone() == (0,)
        assert editor.execute(change, endpoints).rowcount == 1
        editor.commit()
        _assert_directory_refuses_cutoff(editor, directory, legacy, behavior, live_wal)


def test_proxy_text_lists_bounded_operations_without_turns_or_selector_reinterpretation(tmp_path):
    path = tmp_path / "proxy.sqlite"
    recorder = Recorder(path, capture="metadata",
                        coverage={"producers": {"model": None, "host": None, "mcp": "mfr.proxy"},
                                        "model_complete": False})
    run = recorder.capture_scope().run_id
    starts = []
    try:
        for name in ("synthetic\x1b[31m\u009b", "another"):
            start = recorder.start_operation(scope=recorder.capture_scope(), client_id="test",
                                             method="tools/call", name=name, arguments={})
            assert start.status == "accepted"
            starts.append(start)
            assert recorder.finish_operation(start.ticket, status="ok", result="42").status == "accepted"
    finally:
        assert recorder.close().portable
    text = _installed(tmp_path, "turns", tmp_path, "--text", "--limit", "1", "--max-output-bytes", "1024")
    assert text.returncode == 0, text
    assert "MCP-only" in text.stdout and "CUTOFF" in text.stdout
    assert "Operation " in text.stdout and "tools/call" in text.stdout and '"ok"' in text.stdout
    assert starts[0].operation_id in text.stdout and starts[1].operation_id not in text.stdout
    assert "\\u001b" in text.stdout and "\\u009b" in text.stdout
    assert len(text.stdout.encode()) <= 1024 and str(path.resolve()) in text.stdout
    ordinary = _installed(tmp_path, "turns", path)
    assert json.loads(ordinary.stdout) == inspect.find_turns(path, run)
    for selector in (["--last"], ["--host-outcome", "returned"], ["--cursor", "invalid"]):
        filtered = _installed(tmp_path, "turns", path, "--text", *selector)
        assert "Operation " not in filtered.stdout
    doctor = _installed(tmp_path, "doctor", path)
    assert doctor.returncode == 0 and "MCP-only" in doctor.stdout
    assert all(item.event_id in doctor.stdout for item in starts)


def test_installed_demo_uses_fresh_paths_and_real_gate_exits(tmp_path):
    parent = tmp_path / "recording parent's folder"
    parent.mkdir()
    cli = Path(sys.executable).with_name("evidattice")
    version = subprocess.run([str(cli), "--version"], cwd=tmp_path, capture_output=True,
                             text=True, timeout=20, check=True)
    assert version.stdout == "evidattice 0.5.28\n"
    generated = []
    for command in ([sys.executable, "-I", "-B", "-m", "evidattice.demo"], [str(cli), "demo"]):
        demo = subprocess.run([*command, "--output-dir", str(parent)], cwd=tmp_path,
                              capture_output=True, text=True, timeout=20, check=True)
        assert "Synthetic controlled observations" in demo.stdout
        commands = [shlex.split(line) for line in demo.stdout.splitlines() if line.startswith("evidattice gate ")]
        assert len(commands) == 5
        target = Path(commands[0][2])
        assert target.is_absolute() and target == parent.resolve() / "evidattice-demo.sqlite"
        assert [p.name for p in parent.iterdir()] == ["evidattice-demo.sqlite"]
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            tagged = dict(db.execute(
                "SELECT json_extract(environment_json, '$.demo_case'), run_id FROM runs"
            ).fetchall())
        assert set(tagged) == {"faithful", "mutated", "incomplete", "mixed"}
        generated.append(set(tagged.values()))
        for args, expected in zip(commands, [0, 2, 4, 4, 0], strict=True):
            result = _installed(tmp_path, *args[1:], "--max-output-bytes", "1024")
            assert result.returncode == expected, result
            assert "VERDICT: " + {0: "PASS", 2: "FAIL", 4: "UNKNOWN"}[expected] in result.stdout
            assert "Answer comparison scope:" in result.stdout and len(result.stdout.encode()) <= 1024
        default_gate = _installed(tmp_path, "gate", target)
        assert default_gate.returncode == 0 and json.loads(default_gate.stdout)["data"]["status"] == "pass"
    assert generated[0].isdisjoint(generated[1])

    explicit = tmp_path / "custom-demo.sqlite"
    explicit_demo = subprocess.run([str(cli), "demo", "--output", str(explicit)], cwd=tmp_path,
                                   capture_output=True, text=True, timeout=20, check=True)
    assert explicit.is_file() and f"Recording: {shlex.quote(str(explicit.resolve()))}" in explicit_demo.stdout
    assert not any(Path(str(explicit) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))

    foreign = tmp_path / "foreign.sqlite"
    foreign.write_bytes(b"preserve foreign bytes")
    refused = subprocess.run([str(cli), "demo", "--output", str(foreign)], cwd=tmp_path,
                             capture_output=True, text=True, timeout=20)
    assert refused.returncode == 1 and foreign.read_bytes() == b"preserve foreign bytes"


@pytest.fixture
def command_recording(tmp_path):
    path = tmp_path / "input ? #.sqlite"
    source, symbols = integration_recording()
    shutil.copyfile(source, path)
    cwd = tmp_path / "outside-checkout"
    cwd.mkdir()
    return path, symbols, cwd


def _argv(entry):
    return [str(Path(sys.executable).with_name("evidattice"))] if entry == "evidattice" else [sys.executable, "-I", "-B", "-m", "evidattice"]


def _command(entry, args, cwd):
    process = subprocess.run(_argv(entry) + [str(arg) for arg in args], cwd=cwd,
                             capture_output=True, text=True, timeout=20)
    assert process.stdout, "Every ordinary installed command must return one JSON result, including expected failures."
    result, end = json.JSONDecoder().raw_decode(process.stdout)
    check.equal(process.stdout[end:], "\n", msg="Only one terminal newline follows the single CLI JSON value.")
    check.equal(process.stdout, json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n",
                msg="The installed CLI emits compact finite UTF-8 JSON without progress text.")
    check.equal(process.stderr, "", msg="Expected CLI results must not contaminate stderr with tracebacks or parser prose.")
    check.equal(set(result), {"format", "operation", "ok", "scope", "data", "unknowns", "cutoffs",
                             "diagnostics_omitted", "error", "untrusted_content"},
                msg="CLI and Python expose precisely the versioned envelope keys.")
    expected_format = "mfr.diagnose/1" if args[0] == "doctor" else "mfr.inspect/1"
    check.equal(result["format"], expected_format, msg="All installed routes use the assigned inspection format.")
    check.is_true(result["untrusted_content"], msg="Successful and failed CLI output retains its untrusted-content marker.")
    return process, result


def _refusal(process, result, operation, code="invalid_request", exit_code=1, reason=None):
    assert isinstance(result.get("error"), dict), "The intended negative control must return a structured public error."
    check.equal(process.returncode, exit_code, msg="The expected-failure command must use its specifically assigned exit status.")
    check.equal(result["operation"], operation, msg="Parser and operation failures retain the assigned Python operation name.")
    check.equal(result["error"]["code"], code, msg="The named negative control must reach the intended error category.")
    if reason is not None:
        check.equal(result["error"]["reason"], reason, msg="This refusal must preserve its pinned, machine-readable reason.")
    check.is_false(result["ok"], msg="Expected command failures cannot claim successful inspection.")
    check.is_none(result["data"], msg="A failed command cannot emit partial successful data.")
    check.less_equal(len(process.stdout[:-1].encode("utf-8")), 1024, msg="Parser and operational errors remain within the independent error byte cap.")


@pytest.mark.parametrize("entry", ["evidattice", "module"])
@pytest.mark.parametrize("command", ["schema", "runs", "check", "turns", "explain", "payload", "slice", "sql"])
def test_installed_entrypoints_match_public_python(command_recording, entry, command):
    path, symbols, cwd = command_recording
    common = ["--max-output-bytes", "1048576"]
    if command == "schema":
        args, expected = ["schema"], inspect.schema()
    elif command == "runs":
        args = ["runs", path, "--limit", "1"] + common
        expected = inspect.runs(path, limit=1, max_output_bytes=1_048_576)
    elif command == "check":
        args = ["check", path, "--run", symbols["R"], "--expect", "model,host,mcp"] + common
        expected = inspect.check(path, symbols["R"], ["model", "host", "mcp"], max_output_bytes=1_048_576)
    elif command == "turns":
        filters = {"condition_key": "350e533bc07966f3aa72b68318c590452d306846b121f2cf29c2587ef50faec4",
                   "host_outcome": "returned", "capture_state": "complete", "tool_error": False,
                   "text_mismatch": True, "unattributed_operation": False, "forwarded_change": True}
        args = ["turns", path, "--run", symbols["R"], "--condition-key", filters["condition_key"],
                "--host-outcome", "returned", "--capture-state", "complete", "--tool-error", "false",
                "--text-mismatch", "true", "--unattributed-operation", "false", "--forwarded-change", "true",
                "--limit", "1"] + common
        expected = inspect.find_turns(path, symbols["R"], filters=filters, limit=1, max_output_bytes=1_048_576)
    elif command == "explain":
        args = ["explain", path, "--run", symbols["R"], "--turn", symbols["T1"], "--model-call", symbols["M0"]] + common
        expected = inspect.explain(path, symbols["R"], symbols["T1"], symbols["M0"], max_output_bytes=1_048_576)
    elif command == "payload":
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
            artifact = connection.execute("SELECT prompt_ref FROM turns WHERE turn_id=?", (symbols["T1"],)).fetchone()[0]
        args = ["payload", path, artifact, "--run", symbols["R"], "--offset", "0", "--max-bytes", "4"] + common
        expected = inspect.payload(path, symbols["R"], artifact, 0, 4, max_output_bytes=1_048_576)
    elif command == "slice":
        args = ["slice", path, symbols["R0"], "--run", symbols["R"], "--limit", "1000", "--max-depth", "12"] + common
        expected = inspect.slice(path, symbols["R"], symbols["R0"], limit=1000, max_depth=12, max_output_bytes=1_048_576)
    else:
        sql, params = "SELECT :text AS name,:number AS value", {"text": "Aé中😀Z", "number": 17}
        args = ["sql", path, sql, "--params", json.dumps(params), "--limit", "200", "--timeout", "10"] + common
        expected = inspect.query(path, sql, params, limit=200, timeout=10, max_output_bytes=1_048_576)
    assert expected["ok"], "Each parity case must first be a successful independent public Python invocation."
    process, result = _command(entry, args, cwd)
    check.equal(process.returncode, 0, msg="Canonical assigned command success has exit zero in both installed entry points.")
    check.equal(result, expected, msg="Installed console/module routes and Python must expose identical scope, data and diagnostics.")
    check.is_false((cwd / "sql").exists(), msg="Command resources must work without a checkout SQL directory.")
    check.is_false((cwd / "scripts").exists(), msg="Assigned installed commands must not depend on sibling reference scripts.")


@pytest.mark.parametrize("entry", ["evidattice", "module"])
@pytest.mark.parametrize("case", ["sql-denial", "unknown-run", "missing-file", "content-disabled"])
def test_installed_entrypoint_errors_match_public_python(command_recording, entry, case):
    path, symbols, cwd = command_recording
    if case == "sql-denial":
        args = ["sql", path, "SELECT random()"]
        expected = inspect.query(path, "SELECT random()")
    elif case == "unknown-run":
        args = ["turns", path, "--run", "absent-run"]
        expected = inspect.find_turns(path, "absent-run")
    elif case == "missing-file":
        absent = cwd / "absent.sqlite"
        args = ["runs", absent]
        expected = inspect.runs(absent)
    else:
        args = ["sql", path, "SELECT 'secret-sentinel'", "--no-content"]
        expected = inspect.query(path, "SELECT 'secret-sentinel'", no_content=True)
    assert not expected["ok"], "Each error parity control must independently reach the expected public API refusal."
    process, result = _command(entry, args, cwd)
    check.equal(result, expected, msg="Both installed executable forms must preserve the exact Python error envelope and reason.")
    check.equal(process.returncode, 3 if case == "missing-file" else 1,
                msg="CLI error parity preserves the distinction between ordinary refusal and unreadable storage.")


@pytest.mark.parametrize("entry", ["evidattice", "module"])
@pytest.mark.parametrize("options,needle", [(["--help"], "snapshot"), (["sql", "--help"], "--params"),
                                             (["--version"], "0.5.28")], ids=["help", "command-help", "version"])
def test_installed_help_and_version_remain_human_text(tmp_path, entry, options, needle):
    process = subprocess.run(_argv(entry) + options, cwd=tmp_path, capture_output=True, text=True, timeout=10)
    check.equal(process.returncode, 0, msg="Explicit help/version is successful human-facing discovery.")
    check.is_in(needle, process.stdout, msg="Human discovery contains the requested assigned command or exact version.")
    check.is_false(process.stdout.lstrip().startswith("{"), msg="Help/version follows the separate text convention instead of a JSON result.")
    check.equal(process.stderr, "", msg="Help/version does not emit an error traceback.")


CLI_ERRORS = [
    (["unassigned-command"], "schema"), (["--no-content", "runs", "DB"], "schema"),
    (["runs"], "runs"), (["runs", "DB", "--text"], "runs"), (["check", "DB", "--acceptance"], "check"),
    (["sql", "DB", "SELECT 1", "--params", "{"], "query"),
    (["sql", "DB", "SELECT 1", "--params", "null"], "query"),
    (["sql", "DB", "SELECT 1", "--params", "[NaN]"], "query"),
    (["sql", "DB", "SELECT 1", "--params", "[{}]"], "query"),
    (["sql", "DB", "SELECT 1", "--params", '{"x":9223372036854775808}'], "query"),
    (["runs", "DB", "--limit", "true"], "runs"), (["runs", "DB", "--limit", "0"], "runs"),
    (["turns", "DB", "--tool-error", "yes"], "find_turns"),
    (["turns", "DB", "--capture-state", "invented"], "find_turns"),
    (["turns", "DB", "--host-outcome", ""], "find_turns"),
    (["turns", "DB", "--condition-key", ""], "find_turns"),
    (["turns", "DB", "--max-output-bytes", "1023"], "find_turns"),
    (["turns", "DB", "--max-output-bytes", "1048577"], "find_turns"),
    (["check", "DB", "--expect", ""], "check"), (["check", "DB", "--expect", "model,model"], "check"),
    (["check", "DB", "--expect", "model,network"], "check"),
    (["payload", "DB", "artifact", "--offset", "-1"], "payload"),
    (["payload", "DB", "artifact", "--max-bytes", "3"], "payload"),
    (["slice", "DB", "event", "--max-depth", "13"], "slice"),
    (["explain", "DB", "--turn", ""], "explain"),
    (["snapshot", "DB", "OUT", "--no-content"], "snapshot"),
    (["snapshot", "DB", "OUT", "--run", "r"], "snapshot"),
    (["snapshot", "DB", "OUT", "--max-output-bytes", "1024"], "snapshot"),
    (["schema", "--no-content"], "schema"), (["sql", "DB", "SELECT 1", "--run", "r"], "query"),
]
CLI_ERROR_IDS = ["unknown-command", "options-before-command", "missing-database", "removed-text",
                 "removed-acceptance", "malformed-json", "null-json-params", "nonfinite-json-params", "nested-json-params",
                 "oversized-json-integer", "boolean-integer-spelling", "zero-limit", "invalid-boolean-filter",
                 "invalid-capture-filter", "empty-outcome-filter", "empty-condition-filter", "small-output-budget",
                 "large-output-budget", "empty-expect", "duplicate-expect", "unknown-expect", "negative-offset",
                 "small-payload-window", "over-depth", "empty-turn", "snapshot-content-option", "snapshot-run-option",
                 "snapshot-budget-option", "schema-content-option", "sql-run-option"]


@pytest.mark.parametrize("args,operation", CLI_ERRORS, ids=CLI_ERROR_IDS)
def test_cli_request_errors_are_bounded_json_before_storage(tmp_path, args, operation):
    # Missing/unknown commands use operation=schema as bounded discovery; there is no extra public 'cli' operation.
    rewritten = [str(tmp_path / "absent.sqlite") if arg == "DB" else str(tmp_path / "out.sqlite") if arg == "OUT" else arg for arg in args]
    process, result = _command("evidattice", rewritten, tmp_path)
    _refusal(process, result, operation)
    check.is_false((tmp_path / "absent.sqlite").exists(), msg="Argument errors cannot create the missing source database.")
    check.is_false((tmp_path / "out.sqlite").exists(), msg="Unsupported snapshot options cannot reserve an output file.")


@pytest.mark.parametrize("entry", ["evidattice", "module"])
@pytest.mark.parametrize("population", [0, 1, 2], ids=["zero-runs", "one-run", "two-runs"])
def test_cli_run_inference_uses_exact_database_cardinality(command_recording, entry, population):
    path, symbols, cwd = command_recording
    with closing(sqlite3.connect(path)) as connection:
        if population == 0:
            connection.execute("DELETE FROM runs")
        elif population == 2:
            connection.execute("INSERT INTO runs(run_id,started_at,environment_json,policy_json,coverage_json) VALUES(?,?,?,?,?)",
                               ("other-run", "later", "{}", "{}", "{}"))
        connection.commit()
    process, listed = _command(entry, ["runs", path, "--limit", "1"], cwd)
    assert listed["ok"], "Discovery must work before selected-run resolution is assessed."
    check.equal(process.returncode, 0, msg="Even empty or multi-run populations remain discoverable.")
    process, selected = _command(entry, ["turns", path, "--limit", "1"], cwd)
    if population == 0:
        _refusal(process, selected, "find_turns", reason="no_runs")
    elif population == 1:
        assert selected["ok"], "Exactly one stored run permits omitted --run selection."
        check.equal(selected["scope"]["run_id"], symbols["R"], msg="Automatic selection uses the actual sole stored identity.")
        check.equal(process.returncode, 0, msg="A single-run inferred navigation command succeeds.")
    else:
        assert selected["ok"], "Omitting --run on a multi-run recording selects the latest run."
        check.equal(selected["scope"]["run_id"], "other-run", msg="Latest-run selection uses started_at DESC, rowid DESC.")
        check.equal(process.returncode, 0, msg="A multi-run navigation command succeeds with default latest run.")
        process, explicit = _command(entry, ["turns", path, "--run", symbols["R"], "--limit", "1"], cwd)
        assert explicit["ok"], "An explicit valid run must remain usable in a multi-run recording."
        check.equal(explicit["scope"]["run_id"], symbols["R"], msg="Explicit --run selects an earlier run.")
        check.equal(process.returncode, 0, msg="Limited discovery pages cannot prevent explicit run selection.")


@pytest.mark.parametrize("case,operation,code,reason", [
    ("run", "find_turns", "unknown_run", "unknown_run"),
    ("turn", "explain", "unknown_turn", "unknown_turn"),
    ("model-call", "explain", "unknown_event", "unknown_model_call"),
    ("artifact", "payload", "unknown_artifact", "unknown_artifact"),
    ("event", "slice", "unknown_event", "unknown_event"),
    ("root-kind", "slice", "invalid_request", None),
], ids=["unknown-run", "unknown-turn", "unknown-selected-model-call", "unknown-artifact", "unknown-event", "wrong-root-kind"])
def test_cli_unknown_id_and_wrong_root_errors(command_recording, case, operation, code, reason):
    path, symbols, cwd = command_recording
    choices = {
        "run": ["turns", path, "--run", "absent-run"],
        "turn": ["explain", path, "--run", symbols["R"], "--turn", "absent-turn"],
        "model-call": ["explain", path, "--run", symbols["R"], "--turn", symbols["T1"], "--model-call", "absent-call"],
        "artifact": ["payload", path, "absent-artifact", "--run", symbols["R"]],
        "event": ["slice", path, "absent-event", "--run", symbols["R"]],
        "root-kind": ["slice", path, symbols["D1"], "--run", symbols["R"]],
    }
    process, result = _command("evidattice", choices[case], cwd)
    _refusal(process, result, operation, code=code, reason=reason)


PAYLOAD_OFFSET_CASES = [
    ("upper-offset", 2 ** 63, 4, "invalid_request", "invalid_offset", "offset must be an integer in its documented range."),
    ("joint-upper-window", 2 ** 63, 3, "invalid_request", "invalid_offset", "offset must be an integer in its documented range."),
    ("joint-negative-window", -1, 3, "invalid_request", "invalid_offset", "offset must be an integer in its documented range."),
    ("valid-upper-bad-window", 2 ** 63 - 1, 3, "invalid_request", "invalid_max_bytes", "max_bytes must be an integer in its documented range."),
    ("valid-upper-policy", 2 ** 63 - 1, 4, "content_disabled", "no_content", "Explicit content access is disabled by this output policy."),
    ("zero-policy", 0, 4, "content_disabled", "no_content", "Explicit content access is disabled by this output policy."),
]


@pytest.mark.parametrize("offset,max_bytes,code,reason,message", [
    pytest.param(offset, max_bytes, code, reason, message, id=case)
    for case, offset, max_bytes, code, reason, message in PAYLOAD_OFFSET_CASES
])
def test_cli_payload_offset_range_and_precedence(tmp_path, offset, max_bytes, code, reason, message):
    path = tmp_path / "absent.sqlite"
    args = ["payload", path, "valid-artifact", "--offset", offset, "--max-bytes", max_bytes, "--no-content"]
    expected = inspect.payload(path, "valid-run", "valid-artifact", offset, max_bytes, no_content=True)
    assert expected["ok"] is False and isinstance(expected.get("error"), dict), "The public Python precedence control must refuse before its literal error and CLI parity are assessed"
    check.equal(expected["error"], {"code": code, "reason": reason, "message": message},
                msg="The Python control independently follows the literal offset, window and content-policy precedence matrix.")
    process, result = _command("evidattice", args, tmp_path)
    _refusal(process, result, "payload", code=code, reason=reason)
    check.equal(result, expected, msg="The installed evidattice command without an explicit run preserves the complete Python payload refusal envelope.")
    for suffix in ("", "-wal", "-shm", "-journal"):
        check.is_false(Path(str(path) + suffix).exists(),
                       msg="Payload argument/policy precedence leaves the absent main file and every SQLite companion absent: " + (suffix or "main"))


def test_cli_payload_valid_upper_neighbor_reaches_retained_boundary(command_recording):
    path, symbols, cwd = command_recording
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute("SELECT a.artifact_id FROM turns t JOIN artifacts a ON a.artifact_id=t.prompt_ref WHERE t.turn_id=? AND a.body_text IS NOT NULL", (symbols["T1"],)).fetchone()
    assert row is not None, "The stored canonical T1 prompt must be retained before exercising an in-range offset beyond its actual UTF-8 boundary"
    artifact_id = row[0]
    before = path.read_bytes()
    expected = inspect.payload(path, symbols["R"], artifact_id, 2 ** 63 - 1, 4)
    assert expected["ok"] is False and isinstance(expected.get("error"), dict), "The valid integer upper neighbor must reach a structured retained-content refusal before CLI parity is inspected"
    check.equal(expected["error"], {"code": "invalid_request", "reason": "invalid_offset", "message": "offset exceeds retained UTF-8 content."},
                msg="The valid integer upper neighbor passes range validation and is rejected only by the stored UTF-8 content boundary.")
    process, result = _command("evidattice", ["payload", path, artifact_id, "--run", symbols["R"], "--offset", 2 ** 63 - 1, "--max-bytes", 4], cwd)
    _refusal(process, result, "payload", reason="invalid_offset")
    check.equal(result, expected, msg="The installed evidattice command with an explicit run preserves the exact retained-boundary Python envelope for the legal integer upper neighbor.")
    check.equal(path.read_bytes(), before, msg="Both the public and installed retained-boundary refusals leave the source recording byte-for-byte unchanged.")


@pytest.mark.parametrize("kind,code", [("missing", "recording_unreadable"), ("invalid", "recording_unreadable"),
                                        ("version", "incompatible_schema"), ("structure", "incompatible_schema")],
                         ids=["missing-file", "invalid-bytes", "wrong-version", "missing-required-schema"])
def test_cli_operational_errors_have_exit_three(command_recording, kind, code):
    path, symbols, cwd = command_recording
    if kind == "missing":
        path.unlink()
    elif kind == "invalid":
        path.write_bytes(b"readable but not a SQLite recording")
    else:
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("PRAGMA user_version=7" if kind == "version" else "DROP VIEW answer_occurrences")
            connection.commit()
    before = path.read_bytes() if path.exists() else None
    process, result = _command("module", ["runs", path], cwd)
    _refusal(process, result, "runs", code=code, exit_code=3)
    check.equal(path.read_bytes() if path.exists() else None, before, msg="Storage/schema failure cannot repair or rewrite the input recording.")


@pytest.mark.parametrize(("profile", "code"), [
    ("foreign", "incompatible_schema"), ("behavior", "incompatible_profile"),
])
def test_installed_commands_refuse_nonlegacy_profiles(command_recording, profile, code):
    path, symbols, cwd = command_recording
    if profile == "foreign":
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("PRAGMA application_id = 0x51525354")
    else:
        path = behavior_recording(cwd / "behavior.sqlite")
    before = path.read_bytes()
    output = cwd / "refused.sqlite"
    for command, options in (
        ("runs", []), ("check", []), ("turns", []), ("explain", ["--last"]), ("doctor", ["--json"]),
        ("payload", ["unused-artifact"]), ("slice", ["unused-request"]),
        ("sql", ["SELECT run_id FROM runs"]), ("gate", []), ("snapshot", [output]),
    ):
        process, result = _command("evidattice", [command, path, *options], cwd)
        operation = {"turns": "find_turns", "doctor": "diagnose", "sql": "query"}.get(command, command)
        assert process.returncode == 3, process
        assert result["operation"] == operation, result
        assert result["ok"] is False and result["data"] is None and result["error"]["code"] == code, result

    detail = _installed(cwd, "explain", path, "--run", symbols["R"], "--turn", symbols["T1"],
                        "--model-call", symbols["M0"], "--text")
    assert detail.returncode == 3 and detail.stderr == ""
    assert f"Inspection unavailable: {code}" in detail.stdout
    assert symbols["R"] not in detail.stdout and symbols["M0"] not in detail.stdout
    assert path.read_bytes() == before
    assert not output.exists() and not list(cwd.glob(".evidattice-snapshot-*"))


def test_selected_call_explain_refuses_incompatible_overview(command_recording, capsys, monkeypatch):
    from evidattice.cli import main

    legacy, symbols, cwd = command_recording
    behavior = behavior_recording(cwd / "behavior.sqlite")
    original = inspect.explain
    calls = []

    def explain(path, run_id, turn_id, model_call_id=None, **options):
        # A profile change is visible only on the independent overview read.
        actual = path if model_call_id is not None else behavior
        result = original(actual, run_id, turn_id, model_call_id, **options)
        calls.append((result["ok"], result["error"]))
        return result

    monkeypatch.setattr(inspect, "explain", explain)
    monkeypatch.setattr(sys, "argv", ["evidattice", "explain", str(legacy), "--run", symbols["R"],
                                      "--turn", symbols["T1"], "--model-call", symbols["M0"], "--text"])
    assert main() == 3
    output = capsys.readouterr()
    assert calls[0] == (True, None) and len(calls) == 2
    assert calls[1][0] is False and calls[1][1]["code"] == "incompatible_profile"
    assert output.err == "" and "Inspection unavailable: incompatible_profile" in output.out
    assert symbols["R"] not in output.out and symbols["M0"] not in output.out


def test_cli_budget_counts_utf8_json_without_terminal_newline(command_recording):
    path, symbols, cwd = command_recording
    sql = "WITH RECURSIVE n(x) AS (SELECT 0 UNION ALL SELECT x+1 FROM n WHERE x<7) SELECT x,? FROM n"
    params = ['Aé中😀"\\\n' * 12]
    expected = inspect.query(path, sql, params)
    assert expected["ok"], "The full reference query must succeed before its exact encoded budget is selected."
    budget = len(json.dumps(expected, ensure_ascii=False, separators=(",", ":")).encode())
    assert budget >= 1024, "The multibyte control must require at least the minimum legal envelope budget."
    process, result = _command("evidattice", ["sql", path, sql, "--params", json.dumps(params), "--max-output-bytes", str(budget)], cwd)
    check.equal(result, expected, msg="An exact JSON byte cap must preserve the complete Python-equivalent response.")
    check.equal(len(process.stdout.encode("utf-8")), budget + 1, msg="The CLI's single newline is explicitly outside the output budget.")


def test_installed_cli_imports_from_distribution_outside_checkout(command_recording):
    path, symbols, cwd = command_recording
    probe = '''import importlib.metadata,json,pathlib,sys
import evidattice,evidattice.cli,evidattice.inspect
print(json.dumps({"prefix":sys.prefix,"package":evidattice.__file__,"cli":evidattice.cli.__file__,"reader":evidattice.inspect.__file__,"version":importlib.metadata.version("evidattice")}))
'''
    process = subprocess.run([sys.executable, "-I", "-B", "-c", probe], cwd=cwd, capture_output=True, text=True, timeout=10)
    assert process.returncode == 0, "Installed provenance must be established by a fresh isolated interpreter."
    observed = json.loads(process.stdout)
    for name in ("package", "cli", "reader"):
        check.is_true(Path(observed[name]).resolve().is_relative_to(Path(observed["prefix"]).resolve()),
                      msg="The " + name + " module must come from the installed distribution, never the checkout.")
    check.equal(observed["version"], "0.5.28", msg="The subprocess exercises this release version.")
    check.equal(importlib.metadata.version("evidattice"), observed["version"],
                msg="The direct Python test and isolated CLI probe identify the same installed version.")


@pytest.fixture
def stored_coverage_directory(tmp_path, monkeypatch):
    from evidattice import behavior as capture
    from evidattice.behavior import BehaviorObservation, BehaviorProducer

    directory = tmp_path / "recordings"
    directory.mkdir()
    legacy = _legacy_next_to_live_wait(tmp_path, directory)
    recording = directory / "newer-behavior.sqlite"
    start, end = "2026-01-01T00:00:00+00:00", "2026-01-01T00:01:00+00:00"
    now = "2026-01-01T00:00:30+00:00"
    monkeypatch.setattr(capture, "_now", lambda: now)
    observation = None
    producer = BehaviorProducer(
        "fixture-observer", "fixture-source", "db", "fixture.receipt", "coverage selection",
        mode="observe", observer=lambda: observation,
    )
    with BehaviorRecorder(recording, producers=[producer]) as recorder:
        with recorder.scenario("coverage selection") as execution:
            scopes = {
                name: execution.declare_coverage(
                    source_id="fixture-source", family="db", population={"name": name}, predicate={},
                    window_start=start, window_end=end, terminal_barrier="sealed", expected_inputs=["seat"],
                )
                for name in ("affected", "neighbor")
            }

            def emit(occurrence, population=None, slot=None):
                nonlocal observation
                observation = BehaviorObservation(occurrence, coverage=scopes.get(population), input_id=slot)
                return execution.observe_event(producer)

            input_receipt = emit("first-input", "affected", "seat")
            emit("neighbor-input", "neighbor", "seat")
            now = end
            terminals = {name: emit(f"{name}-terminal", name) for name in scopes}
            late_receipt = emit("late-fixture")
            execution.complete_coverage(scopes["affected"], witness=terminals["affected"])
            execution.complete_coverage(
                scopes["neighbor"], witness=terminals["neighbor"], reason="fixture completion incomplete",
            )
    os.utime(recording, (300, 300))
    return directory, legacy, recording, {
        "affected": scopes["affected"].coverage_id,
        "neighbor": scopes["neighbor"].coverage_id,
        "input_event": input_receipt.event_id,
        "late_event": late_receipt.event_id,
        "terminal": terminals["affected"].event_id,
        "neighbor_terminal": terminals["neighbor"].event_id,
    }


def test_stored_coverage_valid_partial_neighbor_remains_profile_eligible(stored_coverage_directory):
    directory, legacy, recording, _ = stored_coverage_directory
    cwd = directory.parent
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        outcomes = reader.execute(
            "SELECT json_extract(c.population_json,'$.name'),c.status,c.loss_count,c.reason,c.terminal_barrier,"
            "       c.expected_inputs_json,c.available_inputs_json,e.source_event_id,e.witness_class,"
            "       e.provenance,e.observed_at=c.window_end "
            "FROM coverage c JOIN events e ON (c.run_id,c.execution_id,c.completion_event_id)="
            "(e.run_id,e.execution_id,e.event_id) ORDER BY 1"
        ).fetchall()
        assert outcomes == [
            ("affected", "complete", 0, None, "sealed", '["seat"]', '["seat"]',
             "affected-terminal", "boundary_adapter", "observed", 1),
            ("neighbor", "partial", 0, "completion_reported_incomplete", "sealed", '["seat"]', '["seat"]',
             "neighbor-terminal", "boundary_adapter", "observed", 1),
        ]
    explicit_output = cwd / "explicit-v7-copy.sqlite"
    for result in (_installed(cwd, "gate", recording), _installed(cwd, "snapshot", recording, explicit_output)):
        assert (result.returncode, result.stderr) == (3, "")
        refused = json.loads(result.stdout)
        assert (refused["ok"], refused["data"]) == (False, None)
        assert (refused["error"]["code"], refused["error"]["reason"]) == ("incompatible_profile", "behavior_recording")
    assert not list(cwd.glob(f"{explicit_output.name}*"))
    selected_legacy = "Selected recording: " + json.dumps(str(legacy)) + "\n"
    gate = _installed(cwd, "gate", directory)
    assert (gate.returncode, gate.stderr, json.loads(gate.stdout)["data"]["status"]) == (0, selected_legacy, "pass")
    output = cwd / "healthy-legacy-copy.sqlite"
    snapshot = _installed(cwd, "snapshot", directory, output)
    assert (snapshot.returncode, snapshot.stderr) == (0, selected_legacy)
    assert inspect.runs(output)["data"] == inspect.runs(legacy)["data"]
    assert not list(cwd.glob(".evidattice-snapshot-*"))


@pytest.mark.parametrize("live_wal", [False, True], ids=["portable", "live-wal"])
@pytest.mark.parametrize("change", [
    pytest.param("UPDATE coverage SET loss_count=1 WHERE coverage_id=:affected", id="positive-loss"),
    pytest.param("UPDATE coverage SET sampling_json=json_object('sampled',json('true')) "
                 "WHERE coverage_id=:affected", id="sampled"),
    pytest.param("UPDATE coverage SET available_inputs_json='[]' WHERE coverage_id=:affected", id="unavailable-slot"),
    pytest.param("UPDATE events SET details_json=json_remove(details_json,'$.coverage') "
                 "WHERE event_id=:input_event", id="missing-observed-receipt"),
    pytest.param("UPDATE events SET details_json=json_set(details_json,'$.coverage',"
                 "json_object('coverage_id',:affected,'input_id','seat')) WHERE event_id=:late_event",
                 id="late-observed-receipt"),
    pytest.param("UPDATE coverage SET completion_event_id=:neighbor_terminal WHERE coverage_id=:affected",
                 id="neighbor-terminal"),
    pytest.param("UPDATE events SET provenance='declared',witness_class='app_reported' WHERE event_id=:terminal",
                 id="application-terminal"),
    pytest.param("UPDATE coverage SET status='complete' WHERE coverage_id=:neighbor", id="explicit-incomplete-reason"),
    pytest.param("UPDATE coverage SET terminal_barrier=NULL WHERE coverage_id=:affected", id="null-terminal-barrier"),
    pytest.param("UPDATE coverage SET terminal_barrier='' WHERE coverage_id=:affected", id="empty-terminal-barrier"),
])
def test_stored_coverage_contradiction_refuses_gate_and_snapshot(stored_coverage_directory, live_wal, change):
    directory, legacy, recording, identifiers = stored_coverage_directory
    def semantic_rows(connection):
        return (
            connection.execute(
                "SELECT coverage_id,status,loss_count,sampling_json,available_inputs_json,completion_event_id,"
                "       reason,terminal_barrier FROM coverage ORDER BY coverage_id"
            ).fetchall(),
            connection.execute(
                "SELECT event_id,provenance,witness_class,details_json FROM events ORDER BY event_id"
            ).fetchall(),
        )

    _assert_stored_recording_damage_refused(directory, legacy, recording, identifiers, live_wal, change, semantic_rows)


def _assert_stored_recording_damage_refused(directory, legacy, recording, identifiers, live_wal, change, semantic_rows):
    cwd = directory.parent
    with closing(sqlite3.connect(recording)) as writer:
        writer.execute("PRAGMA foreign_keys=ON")
        if live_wal:
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
            writer.execute("PRAGMA wal_autocheckpoint=0")
        healthy = semantic_rows(writer)
        if callable(change):
            change(writer, identifiers)
        else:
            assert writer.execute(change, identifiers).rowcount == 1
        writer.commit()
        assert semantic_rows(writer) != healthy
        assert writer.execute("PRAGMA quick_check(1)").fetchall() == [("ok",)]
        assert writer.execute("PRAGMA foreign_key_check").fetchall() == []

        sources = [recording, legacy]
        if live_wal:
            wal = recording.with_name(recording.name + "-wal")
            assert wal.stat().st_size > 0
            sources.append(wal)
            os.utime(recording, (100, 100))
            os.utime(wal, (300, 300))
            with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as main:
                assert semantic_rows(main) == healthy
        else:
            os.utime(recording, (300, 300))

        before = {path: path.read_bytes() for path in sources}
        selected = "Selected recording: " + json.dumps(str(recording)) + "\n"
        for label, source, notice in (("explicit", recording, ""), ("mixed", directory, selected)):
            output = cwd / f"refused-{label}.sqlite"
            for args in (("gate", source), ("snapshot", source, output)):
                result = _installed(cwd, *args)
                envelope = json.loads(result.stdout)
                error = envelope["error"] or {}
                data = envelope["data"]
                observed = (
                    result.returncode, result.stderr, envelope["ok"], envelope["scope"],
                    None if data is None else ("published data", data.get("status")),
                    error.get("code"), error.get("reason"),
                )
                expected = (3, notice, False, {}, None, "recording_unreadable", "storage_failure")
                check.equal(observed, expected, msg=f"{label} {args[0]}")
            check.equal(list(cwd.glob(f"{output.name}*")), [], msg=f"{label} destination")
            check.equal(list(cwd.glob(".evidattice-snapshot-*")), [], msg=f"{label} staging")
        assert {path: path.read_bytes() for path in sources} == before


def _ordinary_operation_directory(tmp_path, monkeypatch, state):
    from types import SimpleNamespace

    from evidattice import behavior as capture

    class WithheldNativeFailure(Exception):
        pass

    directory = tmp_path / "recordings"
    directory.mkdir()
    legacy = _legacy_next_to_live_wait(tmp_path, directory)
    recording = directory / "newer-behavior.sqlite"
    native = tmp_path / "active-source.sqlite" if state == "running" else recording
    clock_ns = 10
    monkeypatch.setattr(capture, "_now", lambda: "2026-01-01T00:00:00+00:00")
    monkeypatch.setattr(capture, "time", SimpleNamespace(
        monotonic=capture.time.monotonic, monotonic_ns=lambda: clock_ns,
    ))

    with BehaviorRecorder(native, deny_values=["WithheldNativeFailure"]) as recorder:
        with recorder.scenario("synthetic scenario") as execution:
            execution.business_event(
                "function.returned", source_id="custom-business", source_event_id="custom-v2",
                component="fixture", version=2,
            )
            for kind in ("function.start", "function.returned", "function.exception"):
                for version in (1, 2):
                    execution.business_event(
                        kind, source_id="application", source_event_id=f"custom-{kind}-v{version}",
                        component="behavior", version=version,
                    )
            if state == "incomplete":
                with recorder._write() as connection:
                    connection.execute(
                        "CREATE TEMP TRIGGER fail_ordinary_finish AFTER UPDATE OF status ON main.operations "
                        "WHEN NEW.status='returned' "
                        "BEGIN SELECT RAISE(ABORT, 'synthetic operation finish failure'); END"
                    )
            clock_ns = 100
            with execution.operation("same work"):
                if state == "running":
                    with (
                        closing(sqlite3.connect(native.as_uri() + "?mode=ro", uri=True)) as source,
                        closing(sqlite3.connect(recording)) as destination,
                    ):
                        source.backup(destination)
                        assert destination.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
                clock_ns = 110
            if state == "settled":
                clock_ns = 100
                with execution.operation("same work"):
                    clock_ns = 110
                clock_ns = 100
                with pytest.raises(WithheldNativeFailure):
                    with execution.operation("same work"):
                        clock_ns = 110
                        raise WithheldNativeFailure("synthetic application failure")
            elif state == "incomplete":
                assert recorder.loss_counts == {"storage_error": 1}
    os.utime(recording, (300, 300))
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        operations = reader.execute(
            "SELECT operation_id,start_event_id,end_event_id FROM operations ORDER BY rowid"
        ).fetchall()
    labels = ("first", "peer", "exception") if state == "settled" else ("first",)
    assert len(operations) == len(labels)
    parameters = {
        f"{label}_{field}": value
        for label, operation in zip(labels, operations)
        for field, value in zip(("operation", "start", "end"), operation)
    }
    parameters["extra_event"] = "11111111111111111111111111111111"
    return directory, legacy, recording, parameters


@pytest.mark.parametrize("state", ["settled", "running", "incomplete"])
def test_ordinary_operation_valid_profile_does_not_shadow_legacy(tmp_path, monkeypatch, state):
    directory, legacy, recording, _ = _ordinary_operation_directory(tmp_path, monkeypatch, state)
    expected = {
        "settled": ("clean", [
            ("returned", "returned", None, "function.start", "function.returned"),
            ("returned", "returned", None, "function.start", "function.returned"),
            ("exception", "exception", None, "function.start", "function.exception"),
        ]),
        "running": ("open", [("running", None, None, "function.start", None)]),
        "incomplete": ("incomplete", [("incomplete", None, None, "function.start", None)]),
    }
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        state_row = reader.execute("SELECT close_state FROM runs").fetchone()[0]
        operations = reader.execute(
            "SELECT o.status,o.native_outcome,o.exception_type,s.kind,e.kind FROM operations o "
            "JOIN events s ON (s.run_id,s.execution_id,s.event_id)=(o.run_id,o.execution_id,o.start_event_id) "
            "LEFT JOIN events e ON (e.run_id,e.execution_id,e.event_id)=(o.run_id,o.execution_id,o.end_event_id) "
            "ORDER BY o.rowid"
        ).fetchall()
        assert (state_row, operations) == expected[state]
        assert reader.execute(
            "SELECT kind,event_version FROM events WHERE family='business' AND source_id='custom-business'"
        ).fetchall() == [("function.returned", 2)]
        assert reader.execute(
            "SELECT kind,event_version FROM events WHERE family='business' AND source_id='application' "
            "AND component='behavior' AND provenance='declared' ORDER BY kind,event_version"
        ).fetchall() == [
            (f"function.{kind}", version)
            for kind in ("exception", "returned", "start")
            for version in (1, 2)
        ]

    before = {path: path.read_bytes() for path in (recording, legacy)}
    explicit_copy = tmp_path / "explicit-v7.sqlite"
    for command in (_installed(tmp_path, "gate", recording), _installed(tmp_path, "snapshot", recording, explicit_copy)):
        result = json.loads(command.stdout)
        assert (command.returncode, command.stderr, result["ok"], result["data"]) == (3, "", False, None)
        assert (result["error"]["code"], result["error"]["reason"]) == ("incompatible_profile", "behavior_recording")
    assert not list(tmp_path.glob(f"{explicit_copy.name}*"))
    notice = "Selected recording: " + json.dumps(str(legacy)) + "\n"
    gate = _installed(tmp_path, "gate", directory)
    assert (gate.returncode, gate.stderr, json.loads(gate.stdout)["data"]["status"]) == (0, notice, "pass")
    snapshot_file = tmp_path / "older-copy.sqlite"
    snapshot = _installed(tmp_path, "snapshot", directory, snapshot_file)
    assert (snapshot.returncode, snapshot.stderr) == (0, notice)
    assert inspect.runs(snapshot_file)["data"] == inspect.runs(legacy)["data"]
    assert not list(tmp_path.glob(".evidattice-snapshot-*"))
    assert {path: path.read_bytes() for path in before} == before


_CLONE_NATIVE_ENDPOINT = (
    "INSERT INTO events (run_id,execution_id,event_id,family,kind,event_version,source_id,source_event_id,"
    "component,provenance,witness_class,observed_at,timestamp_source,monotonic_ns,details_json) "
    "SELECT run_id,execution_id,:extra_event,family,{kind},event_version,source_id,:extra_event,"
    "component,provenance,witness_class,observed_at,timestamp_source,monotonic_ns,details_json "
    "FROM events WHERE event_id={source}"
)


@pytest.mark.parametrize("live_wal", [False, True], ids=["portable", "live-wal"])
@pytest.mark.parametrize(("state", "change"), [
    pytest.param("settled", "UPDATE operations SET start_event_id=:peer_start WHERE operation_id=:first_operation",
                 id="borrowed-same-outcome-start"),
    pytest.param("settled", "UPDATE operations SET end_event_id=:peer_end WHERE operation_id=:first_operation",
                 id="borrowed-same-outcome-end"),
    pytest.param("settled", "UPDATE events SET details_json=json_set(details_json,'$.operation_id',:peer_operation) "
                 "WHERE event_id=:first_start", id="start-records-peer-id"),
    pytest.param("settled", "UPDATE events SET details_json=json_set(details_json,'$.operation_id',:peer_operation) "
                 "WHERE event_id=:first_end", id="end-records-peer-id"),
    pytest.param("settled", "UPDATE operations SET native_outcome='exception' WHERE operation_id=:first_operation",
                 id="returned-labeled-exception"),
    pytest.param("settled", "UPDATE operations SET native_outcome='returned' WHERE operation_id=:exception_operation",
                 id="exception-labeled-returned"),
    pytest.param("settled", "UPDATE operations SET native_outcome=NULL WHERE operation_id=:first_operation",
                 id="settled-outcome-absent"),
    pytest.param("settled", "UPDATE events SET kind='function.exception' WHERE event_id=:first_end",
                 id="wrong-terminal-kind"),
    pytest.param("settled", "UPDATE operations SET exception_type='FixtureFailure' WHERE operation_id=:first_operation",
                 id="exception-type-on-return"),
    pytest.param("running", "UPDATE operations SET native_outcome='returned' WHERE operation_id=:first_operation",
                 id="running-claims-settled"),
    pytest.param("incomplete", "UPDATE operations SET native_outcome='exception' WHERE operation_id=:first_operation",
                 id="incomplete-claims-settled"),
    pytest.param("settled", "UPDATE operations SET status='incomplete',native_outcome=NULL,exception_type=NULL,"
                 "end_event_id=NULL,ended_at=NULL,elapsed_ns=NULL WHERE operation_id=:first_operation",
                 id="reverse-return-remains-incomplete"),
    pytest.param("running", "DELETE FROM operations WHERE operation_id=:first_operation",
                 id="reverse-running-owner-removed"),
    pytest.param("settled", "DELETE FROM operations WHERE operation_id=:first_operation",
                 id="reverse-settled-owner-removed"),
    pytest.param("settled", "UPDATE operations SET status='running',native_outcome=NULL,exception_type=NULL,"
                 "end_event_id=NULL,ended_at=NULL,elapsed_ns=NULL WHERE operation_id=:exception_operation",
                 id="reverse-exception-remains-running"),
    pytest.param("settled", _CLONE_NATIVE_ENDPOINT.format(kind="kind", source=":first_start"),
                 id="reverse-extra-start"),
    pytest.param("settled", _CLONE_NATIVE_ENDPOINT.format(kind="kind", source=":first_end"),
                 id="reverse-extra-return"),
    pytest.param("settled", _CLONE_NATIVE_ENDPOINT.format(kind="'function.exception'", source=":first_end"),
                 id="reverse-conflicting-exception"),
])
def test_ordinary_operation_contradiction_refuses_gate_and_snapshot(tmp_path, monkeypatch, live_wal, state, change):
    directory, legacy, recording, identifiers = _ordinary_operation_directory(tmp_path, monkeypatch, state)

    def semantic_rows(connection):
        return (
            connection.execute("SELECT * FROM operations ORDER BY operation_id").fetchall(),
            connection.execute("SELECT * FROM events ORDER BY event_id").fetchall(),
        )

    _assert_stored_recording_damage_refused(directory, legacy, recording, identifiers, live_wal, change, semantic_rows)


@pytest.fixture
def native_fact_witness_directory(tmp_path):
    from evidattice.behavior import BehaviorObservation, BehaviorProducer

    cwd = tmp_path
    directory = cwd / "recordings"
    directory.mkdir()
    legacy = _legacy_next_to_live_wait(cwd, directory)
    source = cwd / "healthy-facts.sqlite"
    producers = [
        BehaviorProducer(
            f"{family}-reader", f"fixture-{family}", family, f"{family}.recorded", "native facts",
            mode="observe", version=2, observer=lambda family=family: BehaviorObservation(f"external-{family}"),
        )
        for family in ("check", "measurement")
    ]
    with BehaviorRecorder(source, producers=producers) as recorder:
        with recorder.scenario("native facts") as execution:
            execution.check("fixture-pass", outcome="pass", actual=42, expected=42)
            execution.check("fixture-unknown", outcome="unknown")
            execution.measure("fixture-count", 42, value_type="int")
            execution.measure("fixture-missing", value_type="int", status="missing", reason="fixture unavailable")
            with execution.wait("fixture wait") as wait:
                wait.cutoff("timeout", unfinished=True)
            execution.measure_censored(
                "fixture-duration", 1, value_type="int", unit="ns", inclusive=False,
                reason="the fixture was unfinished", cutoff=wait,
            )
            for producer in producers:
                execution.observe_event(producer)
    recording = directory / "newer-behavior.sqlite"
    shutil.copyfile(source, recording)
    os.utime(recording, (300, 300))
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        check_id, check_event = reader.execute(
            "SELECT check_id,event_id FROM checks WHERE assertion_id='fixture-pass'"
        ).fetchone()
        measurement_id, measurement_event = reader.execute(
            "SELECT m.measurement_id,m.witness_event_id FROM measurements m "
            "JOIN metric_definitions d USING (definition_id) WHERE d.metric_key='fixture-count'"
        ).fetchone()
    return directory, legacy, recording, {
        "check_id": check_id, "check_event": check_event,
        "measurement_id": measurement_id, "measurement_event": measurement_event,
    }


def test_native_fact_witness_valid_recording_does_not_shadow_legacy(native_fact_witness_directory):
    directory, legacy, recording, _ = native_fact_witness_directory
    cwd = directory.parent
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        assert reader.execute(
            "SELECT c.outcome,e.family,e.kind,e.event_version,e.provenance,e.witness_class FROM checks c "
            "JOIN events e ON (e.run_id,e.execution_id,e.event_id)=(c.run_id,c.execution_id,c.event_id) "
            "ORDER BY c.outcome"
        ).fetchall() == [
            (outcome, "check", "check.recorded", 1, "declared", "app_reported") for outcome in ("pass", "unknown")
        ]
        assert reader.execute(
            "SELECT m.status,m.value_int,m.origin,e.family,e.kind,e.provenance,e.witness_class FROM measurements m "
            "JOIN events e ON (e.run_id,e.execution_id,e.event_id)=(m.run_id,m.execution_id,m.witness_event_id) "
            "ORDER BY m.status"
        ).fetchall() == [
            ("censored", None, "declared", "function", "function.timeout", "observed", "app_reported"),
            ("missing", None, "declared", "measurement", "measurement.recorded", "observed", "app_reported"),
            ("present", 42, "declared", "measurement", "measurement.recorded", "observed", "app_reported"),
        ]
        assert reader.execute(
            "SELECT family,kind,event_version,provenance,witness_class FROM events "
            "WHERE source_id IN ('fixture-check','fixture-measurement') ORDER BY family"
        ).fetchall() == [
            (family, f"{family}.recorded", 2, "observed", "boundary_adapter") for family in ("check", "measurement")
        ]

    before = {path: path.read_bytes() for path in (recording, legacy)}
    explicit_copy = cwd / "explicit-v7.sqlite"
    for command in (_installed(cwd, "gate", recording), _installed(cwd, "snapshot", recording, explicit_copy)):
        result = json.loads(command.stdout)
        assert (command.returncode, command.stderr, result["ok"], result["data"]) == (3, "", False, None)
        assert (result["error"]["code"], result["error"]["reason"]) == ("incompatible_profile", "behavior_recording")
    assert not list(cwd.glob(f"{explicit_copy.name}*"))
    notice = "Selected recording: " + json.dumps(str(legacy)) + "\n"
    gate = _installed(cwd, "gate", directory)
    assert (gate.returncode, gate.stderr, json.loads(gate.stdout)["data"]["status"]) == (0, notice, "pass")
    snapshot_file = cwd / "older-copy.sqlite"
    snapshot = _installed(cwd, "snapshot", directory, snapshot_file)
    assert (snapshot.returncode, snapshot.stderr) == (0, notice)
    assert inspect.runs(snapshot_file)["data"] == inspect.runs(legacy)["data"]
    assert not list(cwd.glob(".evidattice-snapshot-*"))
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize("live_wal", [False, True], ids=["portable", "live-wal"])
@pytest.mark.parametrize("change", [
    pytest.param("UPDATE checks SET event_id=:measurement_event WHERE check_id=:check_id",
                 id="check-points-to-measurement"),
    pytest.param("UPDATE measurements SET witness_event_id=:check_event WHERE measurement_id=:measurement_id",
                 id="measurement-points-to-check"),
    pytest.param("INSERT INTO checks (run_id,execution_id,check_id,event_id,assertion_id,outcome,actual_ref,expected_ref,reason) "
                 "SELECT run_id,execution_id,'extra-'||check_id,:measurement_event,assertion_id,outcome,actual_ref,expected_ref,reason "
                 "FROM checks WHERE check_id=:check_id", id="extra-check-points-to-measurement"),
    pytest.param("INSERT INTO measurements (run_id,execution_id,measurement_id,definition_id,subject_id,grain,"
                 "witness_event_id,source_id,origin,value_type,status,value_int,reason) "
                 "SELECT run_id,execution_id,'extra-'||measurement_id,definition_id,subject_id,grain,"
                 ":check_event,source_id,origin,value_type,status,value_int,reason "
                 "FROM measurements WHERE measurement_id=:measurement_id", id="extra-measurement-points-to-check"),
    pytest.param("UPDATE events SET event_version=2 WHERE event_id=:check_event", id="check-native-version"),
    pytest.param("UPDATE events SET event_version=2 WHERE event_id=:measurement_event", id="measurement-native-version"),
    pytest.param("DELETE FROM checks WHERE check_id=:check_id", id="orphan-check-event"),
    pytest.param("DELETE FROM measurements WHERE measurement_id=:measurement_id", id="orphan-measurement-event"),
    pytest.param("UPDATE events SET witness_class='boundary_adapter' WHERE event_id=:check_event", id="check-witness-class"),
    pytest.param("UPDATE events SET witness_class='boundary_adapter' WHERE event_id=:measurement_event",
                 id="measurement-witness-class"),
    pytest.param("UPDATE measurements SET origin='imported' WHERE measurement_id=:measurement_id",
                 id="measurement-imported-origin"),
])
def test_native_fact_witness_contradiction_refuses_gate_and_snapshot(native_fact_witness_directory, live_wal, change):
    directory, legacy, recording, identifiers = native_fact_witness_directory

    def semantic_rows(connection):
        return (
            connection.execute("SELECT * FROM checks ORDER BY check_id").fetchall(),
            connection.execute("SELECT * FROM measurements ORDER BY measurement_id").fetchall(),
            connection.execute("SELECT * FROM events ORDER BY event_id").fetchall(),
        )

    _assert_stored_recording_damage_refused(directory, legacy, recording, identifiers, live_wal, change, semantic_rows)


@pytest.fixture
def measurement_attribution_directory(tmp_path):
    from evidattice.behavior import BehaviorObservation, BehaviorProducer

    directory = tmp_path / "recordings"
    directory.mkdir()
    legacy = _legacy_next_to_live_wait(tmp_path, directory)
    source = tmp_path / "healthy-measurements.sqlite"
    producer = BehaviorProducer(
        "fixture-meter", "fixture-external", "measurement", "measurement.recorded", "initial",
        mode="observe", version=2, observer=lambda: BehaviorObservation("external-witness"),
    )
    with BehaviorRecorder(source, producers=[producer]) as recorder:
        with recorder.scenario("initial") as execution:
            initial_execution = execution.execution_id
            execution.measure("shared-count", 41, value_type="int")
            execution.measure("shared-count", value_type="int", status="missing", reason="fixture unavailable")
            external = execution.observe_event(producer)
            for cutoff_kind, lower, inclusive in (("timeout", 10, True), ("deadline", 20, False)):
                with execution.wait(f"fixture {cutoff_kind}") as wait:
                    wait.cutoff(cutoff_kind, unfinished=True)
                execution.measure_censored(
                    "shared-duration", lower, value_type="int", unit="ns", inclusive=inclusive,
                    reason="the fixture was unfinished", cutoff=wait,
                )
        with recorder.scenario("sibling") as execution:
            sibling_execution = execution.execution_id
            execution.measure("shared-count", 73, value_type="int")
    recording = directory / "newer-behavior.sqlite"
    shutil.copyfile(source, recording)
    os.utime(recording, (300, 300))
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        exact_facts = dict(reader.execute(
            "SELECT status,measurement_id FROM measurements WHERE execution_id=? AND status<>'censored'",
            (initial_execution,),
        ))
        bounds = dict(reader.execute(
            "SELECT e.kind,m.measurement_id FROM measurements m "
            "JOIN events e ON (e.run_id,e.execution_id,e.event_id)=(m.run_id,m.execution_id,m.censor_event_id)"
        ))
    return directory, legacy, recording, {
        "sibling_execution": sibling_execution, "external_event": external.event_id,
        "present_id": exact_facts["present"], "missing_id": exact_facts["missing"],
        "timeout_id": bounds["function.timeout"], "deadline_id": bounds["function.deadline"],
    }


def test_measurement_attribution_valid_recording_does_not_shadow_legacy(measurement_attribution_directory):
    directory, legacy, recording, _ = measurement_attribution_directory
    cwd = directory.parent
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        exact_facts = reader.execute(
            "SELECT s.scenario_id,m.status,m.value_int,m.subject_id=m.execution_id,m.source_id,"
            "       json_extract(d.source_json,'$.source_id'),m.definition_id "
            "FROM measurements m JOIN metric_definitions d USING (definition_id) "
            "JOIN scenario_executions s ON (s.run_id,s.execution_id)=(m.run_id,m.execution_id) "
            "WHERE d.metric_key='shared-count' ORDER BY s.scenario_id,m.status"
        ).fetchall()
        assert [row[:-1] for row in exact_facts] == [
            ("initial", "missing", None, 1, "application", "application"),
            ("initial", "present", 41, 1, "application", "application"),
            ("sibling", "present", 73, 1, "application", "application"),
        ]
        assert len({row[-1] for row in exact_facts}) == 1
        assert reader.execute(
            "SELECT m.censor_lower_int,m.censor_inclusive,m.origin,e.kind,e.witness_class,"
            "       m.witness_event_id=m.censor_event_id "
            "FROM measurements m JOIN events e "
            "ON (e.run_id,e.execution_id,e.event_id,e.source_id)=(m.run_id,m.execution_id,m.censor_event_id,m.censor_source_id) "
            "WHERE m.status='censored' ORDER BY m.censor_lower_int"
        ).fetchall() == [
            (10, 1, "declared", "function.timeout", "app_reported", 1),
            (20, 0, "declared", "function.deadline", "app_reported", 1),
        ]
        assert reader.execute(
            "SELECT family,kind,event_version,provenance,witness_class FROM events WHERE source_id='fixture-external'"
        ).fetchall() == [("measurement", "measurement.recorded", 2, "observed", "boundary_adapter")]

    before = {path: path.read_bytes() for path in (recording, legacy)}
    explicit_copy = cwd / "explicit-v7.sqlite"
    for command in (_installed(cwd, "gate", recording), _installed(cwd, "snapshot", recording, explicit_copy)):
        result = json.loads(command.stdout)
        assert (command.returncode, command.stderr, result["ok"], result["data"]) == (3, "", False, None)
        assert (result["error"]["code"], result["error"]["reason"]) == ("incompatible_profile", "behavior_recording")
    assert not list(cwd.glob(f"{explicit_copy.name}*"))
    notice = "Selected recording: " + json.dumps(str(legacy)) + "\n"
    gate = _installed(cwd, "gate", directory)
    assert (gate.returncode, gate.stderr, json.loads(gate.stdout)["data"]["status"]) == (0, notice, "pass")
    snapshot_file = cwd / "older-copy.sqlite"
    snapshot = _installed(cwd, "snapshot", directory, snapshot_file)
    assert (snapshot.returncode, snapshot.stderr) == (0, notice)
    assert inspect.runs(snapshot_file)["data"] == inspect.runs(legacy)["data"]
    assert not list(cwd.glob(".evidattice-snapshot-*"))
    assert {path: path.read_bytes() for path in before} == before


_CLONE_MEASUREMENT_TO_EXTERNAL_SOURCE = (
    "INSERT INTO measurements (run_id,execution_id,measurement_id,definition_id,subject_id,grain,"
    "witness_event_id,source_id,origin,value_type,status,value_int,reason) "
    "SELECT run_id,execution_id,'extra-'||measurement_id,definition_id,subject_id,grain,"
    ":external_event,'fixture-external',origin,value_type,status,value_int,reason "
    "FROM measurements WHERE measurement_id={fact}"
)


@pytest.mark.parametrize("live_wal", [False, True], ids=["portable", "live-wal"])
@pytest.mark.parametrize("change", [
    pytest.param("UPDATE measurements SET subject_id=:sibling_execution WHERE measurement_id=:present_id",
                 id="present-subject-is-sibling"),
    pytest.param("UPDATE measurements SET subject_id=:sibling_execution WHERE measurement_id=:missing_id",
                 id="missing-subject-is-sibling"),
    pytest.param(_CLONE_MEASUREMENT_TO_EXTERNAL_SOURCE.format(fact=":present_id"), id="extra-present-source"),
    pytest.param(_CLONE_MEASUREMENT_TO_EXTERNAL_SOURCE.format(fact=":missing_id"), id="extra-missing-source"),
    pytest.param("UPDATE measurements SET origin='imported' WHERE measurement_id=:timeout_id",
                 id="timeout-imported-origin"),
    pytest.param("UPDATE measurements SET origin='observed' WHERE measurement_id=:timeout_id",
                 id="timeout-observed-origin"),
    pytest.param("UPDATE measurements SET origin='imported' WHERE measurement_id=:deadline_id",
                 id="deadline-imported-origin"),
    pytest.param("UPDATE measurements SET origin='observed' WHERE measurement_id=:deadline_id",
                 id="deadline-observed-origin"),
])
def test_measurement_attribution_contradiction_refuses_gate_and_snapshot(measurement_attribution_directory,
                                                                        live_wal, change):
    directory, legacy, recording, identifiers = measurement_attribution_directory

    def semantic_rows(connection):
        return connection.execute("SELECT * FROM measurements ORDER BY measurement_id").fetchall()

    _assert_stored_recording_damage_refused(directory, legacy, recording, identifiers, live_wal, change, semantic_rows)


def _metric_definition_row(connection, key):
    with closing(connection.execute(
        "SELECT * FROM metric_definitions WHERE metric_key=?", (key,)
    )) as cursor:
        return dict(zip((column[0] for column in cursor.description), cursor.fetchone(), strict=True))


def _metric_definition_hash(row):
    from hashlib import sha256

    fields = (
        "namespace", "metric_key", "metric_version", "value_type", "scale", "unit", "grain",
        "cardinality", "is_duration",
    )
    policy_names = ("aggregation", "population", "source", "witness", "retention")
    semantic = {name: row[name] for name in fields}
    semantic.update({name: json.loads(row[f"{name}_json"]) for name in policy_names})
    return sha256(json.dumps(semantic, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


@pytest.fixture
def metric_definition_directory(tmp_path):
    from evidattice.behavior import BehaviorObservation, BehaviorProducer

    directory = tmp_path / "recordings"
    directory.mkdir()
    legacy = _legacy_next_to_live_wait(tmp_path, directory)
    external_source = tmp_path / "external-facts.sqlite"
    with closing(sqlite3.connect(external_source)) as connection, connection:
        connection.execute("CREATE TABLE fixture (receipt TEXT PRIMARY KEY, value INTEGER)")
        connection.execute("INSERT INTO fixture VALUES ('fixture-receipt', 73)")

    def observe():
        with closing(sqlite3.connect(external_source.as_uri() + "?mode=ro", uri=True)) as reader:
            receipt, value = reader.execute("SELECT receipt,value FROM fixture").fetchone()
        return BehaviorObservation(receipt, payload={"value": value})

    producer = BehaviorProducer(
        "fixture-meter", "fixture-external", "measurement", "measurement.recorded", "definitions",
        mode="observe", version=2, observer=observe,
    )
    source = tmp_path / "measurements.sqlite"
    with BehaviorRecorder(source, producers=[producer], tier="T2", allow_fields=["payload"]) as recorder:
        with recorder.scenario("definitions") as execution:
            execution.measure("fixture-count", 41, value_type="int")
            execution.measure("fixture-missing", value_type="int", status="missing", reason="fixture unavailable")
            with execution.wait("fixture wait") as wait:
                wait.cutoff("timeout", unfinished=True)
            execution.measure_censored(
                "fixture-duration", 1, value_type="int", unit="ns", inclusive=False,
                reason="the fixture was unfinished", cutoff=wait,
            )
            external = execution.observe_event(producer)
    recording = directory / "newer-behavior.sqlite"
    shutil.copyfile(source, recording)
    with closing(sqlite3.connect(recording)) as editor, editor:
        editor.execute("PRAGMA foreign_keys=ON")
        application = _metric_definition_row(editor, "fixture-count")
        assert _metric_definition_hash(application) == application["definition_hash"]
        assert editor.execute(
            "UPDATE metric_definitions SET population_json=? WHERE definition_id=?",
            ('{ "scope": "execution", "coverage": "unknown" }', application["definition_id"]),
        ).rowcount == 1
        assert _metric_definition_hash(_metric_definition_row(editor, "fixture-count")) == application["definition_hash"]
        external_definition = dict(
            application, definition_id="fixture-external-definition", metric_key="fixture-external",
            source_json='{"source_id":"fixture-external"}', witness_json='{"class":"boundary_adapter"}',
        )
        unused_definition = dict(application, definition_id="fixture-unused-definition", metric_key="fixture-unused")
        for definition in (external_definition, unused_definition):
            definition["definition_hash"] = _metric_definition_hash(definition)
            names = ",".join(definition)
            placeholders = ",".join("?" for _ in definition)
            editor.execute(f"INSERT INTO metric_definitions ({names}) VALUES ({placeholders})", tuple(definition.values()))
        assert editor.execute(
            "INSERT INTO measurements (run_id,execution_id,measurement_id,definition_id,subject_id,grain,"
            "witness_event_id,source_id,origin,value_type,status,value_int) "
            "SELECT e.run_id,e.execution_id,'fixture-external-measurement',?,e.execution_id,'execution',"
            "e.event_id,e.source_id,'observed','int','present',json_extract(a.body_text,'$.value') "
            "FROM events e JOIN artifacts a ON (a.run_id,a.execution_id,a.artifact_id)="
            "(e.run_id,e.execution_id,e.payload_ref) WHERE e.event_id=?",
            (external_definition["definition_id"], external.event_id),
        ).rowcount == 1
    os.utime(recording, (300, 300))
    return directory, legacy, recording


def test_metric_definition_healthy_recording_does_not_shadow_legacy(metric_definition_directory):
    directory, legacy, recording = metric_definition_directory
    cwd = directory.parent
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        definitions = reader.execute(
            "SELECT d.metric_key,m.status,m.value_int,json_extract(d.aggregation_json,'$.kind'),"
            "       json_extract(d.population_json,'$.coverage'),json_extract(d.source_json,'$.source_id'),"
            "       json_extract(d.witness_json,'$.class'),e.source_id,e.witness_class "
            "FROM metric_definitions d LEFT JOIN measurements m USING (definition_id) "
            "LEFT JOIN events e ON (e.run_id,e.execution_id,e.event_id)=(m.run_id,m.execution_id,m.witness_event_id) "
            "ORDER BY d.metric_key"
        ).fetchall()
        assert definitions == [
            ("fixture-count", "present", 41, "none", "unknown", "application", "app_reported", "application", "app_reported"),
            ("fixture-duration", "censored", None, "none", "unknown", "application", "app_reported", "application", "app_reported"),
            ("fixture-external", "present", 73, "none", "unknown", "fixture-external", "boundary_adapter",
             "fixture-external", "boundary_adapter"),
            ("fixture-missing", "missing", None, "none", "unknown", "application", "app_reported", "application", "app_reported"),
            ("fixture-unused", None, None, "none", "unknown", "application", "app_reported", None, None),
        ]
        for definition in definitions:
            row = _metric_definition_row(reader, definition[0])
            assert _metric_definition_hash(row) == row["definition_hash"]
        assert _metric_definition_row(reader, "fixture-count")["population_json"] == (
            '{ "scope": "execution", "coverage": "unknown" }'
        )

    before = {path: path.read_bytes() for path in (recording, legacy)}
    explicit_copy = cwd / "explicit-v7.sqlite"
    for command in (_installed(cwd, "gate", recording), _installed(cwd, "snapshot", recording, explicit_copy)):
        result = json.loads(command.stdout)
        assert (command.returncode, command.stderr, result["ok"], result["data"]) == (3, "", False, None)
        assert (result["error"]["code"], result["error"]["reason"]) == ("incompatible_profile", "behavior_recording")
    assert not list(cwd.glob(f"{explicit_copy.name}*"))
    notice = "Selected recording: " + json.dumps(str(legacy)) + "\n"
    gate = _installed(cwd, "gate", directory)
    assert (gate.returncode, gate.stderr, json.loads(gate.stdout)["data"]["status"]) == (0, notice, "pass")
    snapshot_file = cwd / "older-copy.sqlite"
    snapshot = _installed(cwd, "snapshot", directory, snapshot_file)
    assert (snapshot.returncode, snapshot.stderr) == (0, notice)
    assert inspect.runs(snapshot_file)["data"] == inspect.runs(legacy)["data"]
    assert not list(cwd.glob(".evidattice-snapshot-*"))
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize("live_wal", [False, True], ids=["portable", "live-wal"])
@pytest.mark.parametrize(("key", "column", "value"), [
    pytest.param("fixture-count", "witness_json", "{}", id="referenced-absent-witness"),
    pytest.param("fixture-external", "witness_json", '{"class":""}', id="empty-witness-class"),
    pytest.param("fixture-count", "witness_json", '{"class":"unrecognized"}', id="unknown-witness-class"),
    pytest.param("fixture-external", "aggregation_json", "{}", id="absent-aggregation"),
    pytest.param("fixture-count", "aggregation_json", '{"kind":""}', id="empty-aggregation-kind"),
    pytest.param("fixture-missing", "population_json", "{}", id="absent-population"),
    pytest.param("fixture-external", "population_json", '{"scope":"","coverage":"unknown"}', id="empty-population-scope"),
    pytest.param("fixture-count", "retention_json", "{}", id="absent-retention"),
    pytest.param("fixture-external", "retention_json", '{"kind":""}', id="empty-retention-kind"),
    pytest.param("fixture-count", "grain", " \t", id="blank-grain"),
    pytest.param("fixture-external", "cardinality", "", id="blank-cardinality"),
    pytest.param("fixture-unused", "definition_hash", "0" * 64, id="unused-wrong-digest"),
    pytest.param("fixture-unused", "source_json", "{}", id="unused-absent-source"),
    pytest.param("fixture-unused", "witness_json", "{}", id="unused-absent-witness"),
    pytest.param("fixture-count", "definition_hash", "0" * 64, id="used-wrong-digest"),
    pytest.param("fixture-count", "source_json", "{}", id="used-absent-source"),
    pytest.param("fixture-duration", "witness_json", "{}", id="censored-absent-witness"),
])
def test_metric_definition_damage_refuses_gate_and_snapshot(metric_definition_directory, live_wal, key, column, value):
    directory, legacy, recording = metric_definition_directory

    def semantic_rows(connection):
        return (
            connection.execute("SELECT * FROM metric_definitions ORDER BY definition_id").fetchall(),
            connection.execute("SELECT * FROM measurements ORDER BY measurement_id").fetchall(),
        )

    def change(editor, _):
        row = _metric_definition_row(editor, key)
        row[column] = value
        if column != "definition_hash":
            row["definition_hash"] = _metric_definition_hash(row)
        if column == "grain":
            editor.execute("PRAGMA defer_foreign_keys=ON")
            assert editor.execute(
                "UPDATE measurements SET grain=? WHERE definition_id=?", (value, row["definition_id"]),
            ).rowcount == 1
        fields = {column: value, "definition_hash": row["definition_hash"]}
        assignments = ",".join(f"{field}=?" for field in fields)
        assert editor.execute(
            f"UPDATE metric_definitions SET {assignments} WHERE definition_id=?",
            (*fields.values(), row["definition_id"]),
        ).rowcount == 1
        changed = _metric_definition_row(editor, key)
        assert changed[column] == value
        assert (changed["definition_hash"] == _metric_definition_hash(changed)) == (column != "definition_hash")

    _assert_stored_recording_damage_refused(directory, legacy, recording, {}, live_wal, change, semantic_rows)
