"""The public snapshot entry shares the installed CLI's backup and refusal rules."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from evidattice import inspect
from evidattice.testing import EvidenceReadError, assert_evidence

from .recordings import behavior_recording
from .test_inspection_snapshot import closed_recording, live_recording, _source_facts


def test_public_snapshot_default_and_installed_cli_share_live_source(live_recording, tmp_path):
    source, recorder = live_recording
    before = _source_facts(source)
    python_output, cli_output = tmp_path / "python.sqlite", tmp_path / "cli.sqlite"
    actual = inspect.snapshot(source, python_output)
    command = subprocess.run(
        [str(Path(sys.executable).with_name("evidattice")), "snapshot", str(source), str(cli_output)],
        cwd=tmp_path, capture_output=True, text=True, timeout=15,
    )
    assert command.returncode == 0 and not command.stderr
    cli = json.loads(command.stdout)
    assert actual["ok"] and actual["operation"] == "snapshot"
    assert actual == {**cli, "data": {**cli["data"], "output_path": str(python_output)}}
    assert actual["data"]["source_run_states"][0]["close_state"] == "open"
    assert _source_facts(python_output) == _source_facts(cli_output) == {**before, "journal_mode": "delete"}
    assert _source_facts(source) == before
    for output in (python_output, cli_output):
        assert not any(Path(str(output) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
    assert recorder.health().ordinary.used_slots == 0


@pytest.mark.parametrize("case,reason", [("self", "self_copy"), ("existing", "destination_exists")])
def test_public_snapshot_refuses_owned_destinations(closed_recording, tmp_path, case, reason):
    output = closed_recording if case == "self" else tmp_path / "owned.sqlite"
    if case == "existing":
        output.write_bytes(b"owned destination")
    before = output.read_bytes()
    result = inspect.snapshot(closed_recording, output)
    assert not result["ok"] and result["error"]["reason"] == reason
    assert output.read_bytes() == before
    assert not list(tmp_path.glob(".evidattice-snapshot-*"))


@pytest.mark.parametrize("timeout", [0, 31, True])
def test_public_snapshot_validates_deadline_before_destination(closed_recording, tmp_path, timeout):
    output = tmp_path / "invalid.sqlite"
    result = inspect.snapshot(closed_recording, output, timeout=timeout)
    assert not result["ok"] and result["error"]["code"] == "invalid_request"
    assert not output.exists() and not list(tmp_path.glob(".evidattice-snapshot-*"))


def test_public_snapshot_backup_failure_removes_private_stage(closed_recording, tmp_path, monkeypatch):
    import evidattice._snapshot as implementation

    output = tmp_path / "failed.sqlite"
    before = closed_recording.read_bytes()

    def fail(ctx, destination):
        assert destination.parent.is_dir()
        raise sqlite3.OperationalError("controlled backup failure")

    monkeypatch.setattr(implementation, "_backup", fail)
    result = inspect.snapshot(closed_recording, output)
    assert not result["ok"] and result["error"]["code"] == "recording_unreadable"
    assert not output.exists() and not list(tmp_path.glob(".evidattice-snapshot-*"))
    assert closed_recording.read_bytes() == before


@pytest.mark.parametrize(("profile", "code", "reason"), [
    ("foreign", "incompatible_schema", "schema_application_id"),
    ("behavior", "incompatible_profile", "behavior_recording"),
])
def test_public_readers_refuse_nonlegacy_profiles(closed_recording, tmp_path, profile, code, reason):
    run = inspect.runs(closed_recording)["data"]["items"][0]["run_id"]
    if profile == "foreign":
        path = closed_recording
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("PRAGMA application_id = 0x51525354")
    else:
        path = behavior_recording(tmp_path / "behavior.sqlite")
    before = path.read_bytes()
    output = tmp_path / "refused-copy.sqlite"
    results = [
        inspect.runs(path),
        inspect.check(path, run),
        inspect.find_turns(path, run),
        inspect.explain(path, run, "unused-turn"),
        inspect.diagnose(path, run),
        inspect.payload(path, run, "unused-artifact"),
        inspect.slice(path, run, "unused-request"),
        inspect.query(path, "SELECT run_id FROM runs"),
        inspect.gate(path, expect=("model", "host", "mcp"), min_activity={"answer_occurrences": 1}),
        inspect.snapshot(path, output),
    ]
    for result in results:
        assert result["ok"] is False and result["data"] is None, result
        assert (result["error"]["code"], result["error"]["reason"]) == (code, reason), result
    with pytest.raises(EvidenceReadError) as denied:
        assert_evidence(path)
    assert denied.value.reason == reason
    assert path.read_bytes() == before
    assert not output.exists() and not list(tmp_path.glob(".evidattice-snapshot-*"))


def test_snapshot_uses_profile_visible_in_accessible_wal(closed_recording, tmp_path):
    source = closed_recording
    output = tmp_path / "refused-wal-copy.sqlite"
    wal = source.with_name(source.name + "-wal")
    with closing(sqlite3.connect(source)) as writer:
        assert writer.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
        assert writer.execute("PRAGMA wal_autocheckpoint = 0").fetchone() == (0,)
        writer.execute("PRAGMA application_id = 0x51525354")
        assert wal.is_file()
        main_before, wal_before = source.read_bytes(), wal.read_bytes()
        assert int.from_bytes(main_before[68:72], "big") == 0
        result = inspect.snapshot(source, output)
        assert result["ok"] is False and result["data"] is None
        assert result["error"]["reason"] == "schema_application_id"
        assert source.read_bytes() == main_before and wal.read_bytes() == wal_before
        assert not output.exists() and not list(tmp_path.glob(".evidattice-snapshot-*"))
