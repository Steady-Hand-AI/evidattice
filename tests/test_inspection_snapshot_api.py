"""The public snapshot entry shares the installed CLI's backup and refusal rules."""
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from evidattice import Recorder, inspect
from evidattice.cli import main as cli_main
from evidattice.testing import EvidenceReadError, assert_evidence

from .test_inspection_snapshot import COVERAGE, closed_recording, live_recording, _drained, _source_facts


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
    ("retired_schema7", "incompatible_schema", "schema_application_id"),
    ("wrong_version", "incompatible_schema", "schema_version"),
])
def test_public_readers_refuse_nonlegacy_profiles(closed_recording, tmp_path, profile, code, reason):
    run = inspect.runs(closed_recording)["data"]["items"][0]["run_id"]
    path = closed_recording
    if profile == "foreign":
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("PRAGMA application_id = 0x51525354")
    elif profile == "retired_schema7":
        path = tmp_path / "retired-schema7.sqlite"
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("PRAGMA application_id = 0x46524248")
            connection.execute("PRAGMA user_version = 7")
            connection.execute("CREATE TABLE runs(run_id TEXT PRIMARY KEY)")
            connection.commit()
    else:
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("PRAGMA user_version = 7")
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


def test_snapshot_overwrite_creates_and_atomically_refreshes_closed_target(live_recording, tmp_path, monkeypatch, capsys):
    source, recorder = live_recording
    output = tmp_path / "refreshable.sqlite"

    first = inspect.snapshot(source, output, overwrite=True)
    assert first["ok"] and first["data"]["journal_mode"] == "delete"
    assert _source_facts(output)["counts"]["turns"] == 1
    assert not any(Path(str(output) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
    first_inode = output.lstat().st_ino

    # Default overwrite=False still refuses the existing Evidattice snapshot untouched.
    before_bytes = output.read_bytes()
    refused = inspect.snapshot(source, output)
    assert not refused["ok"] and refused["error"]["reason"] == "destination_exists"
    assert output.read_bytes() == before_bytes

    # Advance live source, then atomically refresh via CLI --overwrite.
    with recorder.turn("second-turn") as turn:
        assert turn.receipt.status == "accepted"
    _drained(recorder)
    monkeypatch.setattr(sys, "argv", ["evidattice", "snapshot", str(source), str(output), "--overwrite"])
    code = cli_main()
    captured = capsys.readouterr()
    assert code == 0 and captured.err == ""
    refreshed = json.loads(captured.out)
    assert refreshed["ok"] and refreshed["data"]["output_path"] == str(output)
    assert refreshed["data"]["journal_mode"] == "delete" and refreshed["data"]["verified"] is True
    assert _source_facts(output)["counts"]["turns"] == 2
    assert output.lstat().st_ino != first_inode
    assert not any(Path(str(output) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
    assert not list(tmp_path.glob(".evidattice-snapshot-*"))


@pytest.mark.parametrize("bad_overwrite", [1, 0, "true", None])
def test_snapshot_overwrite_rejects_non_boolean(closed_recording, tmp_path, bad_overwrite):
    output = tmp_path / "bad-flag.sqlite"
    result = inspect.snapshot(closed_recording, output, overwrite=bad_overwrite)
    assert not result["ok"]
    assert (result["error"]["code"], result["error"]["reason"]) == ("invalid_request", "invalid_overwrite")
    assert not output.exists() and not list(tmp_path.glob(".evidattice-snapshot-*"))


def test_snapshot_overwrite_refuses_self_copy_and_hardlink(closed_recording, tmp_path):
    before = closed_recording.read_bytes()
    same = inspect.snapshot(closed_recording, closed_recording, overwrite=True)
    assert not same["ok"] and (same["error"]["code"], same["error"]["reason"]) == ("invalid_request", "self_copy")

    hardlink = tmp_path / "hardlink.sqlite"
    os.link(closed_recording, hardlink)
    linked = inspect.snapshot(closed_recording, hardlink, overwrite=True)
    assert not linked["ok"] and (linked["error"]["code"], linked["error"]["reason"]) == ("invalid_request", "self_copy")
    assert closed_recording.read_bytes() == before
    assert not list(tmp_path.glob(".evidattice-snapshot-*"))


def test_snapshot_overwrite_refuses_symlinks_non_regular_wal_and_foreign_targets(closed_recording, tmp_path):
    # 1. Symlink to a closed Evidattice file
    target = tmp_path / "valid-target.sqlite"
    shutil.copyfile(closed_recording, target)
    target_bytes = target.read_bytes()
    live_link = tmp_path / "live-symlink.sqlite"
    live_link.symlink_to(target)
    res_live_link = inspect.snapshot(closed_recording, live_link, overwrite=True)
    assert not res_live_link["ok"]
    assert (res_live_link["error"]["code"], res_live_link["error"]["reason"]) == ("invalid_request", "unsafe_destination")
    assert live_link.is_symlink() and target.read_bytes() == target_bytes

    # 2. Dangling symlink
    dangling = tmp_path / "dangling.sqlite"
    dangling.symlink_to("missing-target.sqlite")
    res_dangling = inspect.snapshot(closed_recording, dangling, overwrite=True)
    assert not res_dangling["ok"]
    assert (res_dangling["error"]["code"], res_dangling["error"]["reason"]) == ("invalid_request", "unsafe_destination")
    assert dangling.is_symlink() and not (tmp_path / "missing-target.sqlite").exists()

    # 3. Directory target
    folder = tmp_path / "dir-target.sqlite"
    folder.mkdir()
    res_dir = inspect.snapshot(closed_recording, folder, overwrite=True)
    assert not res_dir["ok"]
    assert (res_dir["error"]["code"], res_dir["error"]["reason"]) == ("invalid_request", "unsafe_destination")
    assert folder.is_dir()

    # 4. Active WAL recording destination
    active = tmp_path / "active-wal.sqlite"
    rec = Recorder(active, capture="metadata", coverage=COVERAGE)
    try:
        with rec.turn("live"):
            pass
        _drained(rec)
        wal = Path(str(active) + "-wal")
        assert wal.is_file()
        active_before, wal_before = active.read_bytes(), wal.read_bytes()
        res_wal = inspect.snapshot(closed_recording, active, overwrite=True)
        assert not res_wal["ok"]
        assert (res_wal["error"]["code"], res_wal["error"]["reason"]) == ("invalid_request", "destination_open_wal")
        assert active.read_bytes() == active_before and wal.read_bytes() == wal_before
    finally:
        assert rec.close().writer_stopped

    # 5. Orphan sidecars with and without main file
    for suffix in ("-wal", "-shm", "-journal"):
        orphan_base = tmp_path / f"orphan-{suffix.lstrip('-')}.sqlite"
        sidecar = Path(str(orphan_base) + suffix)
        sidecar.write_bytes(b"orphan-sidecar")
        res_orphan = inspect.snapshot(closed_recording, orphan_base, overwrite=True)
        assert not res_orphan["ok"]
        assert (res_orphan["error"]["code"], res_orphan["error"]["reason"]) == ("invalid_request", "destination_open_wal")
        assert sidecar.read_bytes() == b"orphan-sidecar" and not orphan_base.exists()

    # 6. Stopped WAL-header Evidattice DB (header[18:20] == b"\x02\x02", 0 sidecars)
    wal_header = tmp_path / "stopped-wal-header.sqlite"
    shutil.copyfile(closed_recording, wal_header)
    with closing(sqlite3.connect(wal_header)) as conn:
        assert conn.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    assert not any(Path(str(wal_header) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
    wal_header_bytes = wal_header.read_bytes()
    assert wal_header_bytes[18:20] == b"\x02\x02"
    res_wal_hdr = inspect.snapshot(closed_recording, wal_header, overwrite=True)
    assert not res_wal_hdr["ok"]
    assert (res_wal_hdr["error"]["code"], res_wal_hdr["error"]["reason"]) == ("invalid_request", "foreign_destination")
    assert wal_header.read_bytes() == wal_header_bytes

    # 7. Foreign files: plain text, 0-byte, third-party SQLite, and Schema-7 behavior DB
    text_file = tmp_path / "notes.sqlite"
    text_file.write_bytes(b"user text content")
    empty_file = tmp_path / "empty.sqlite"
    empty_file.write_bytes(b"")
    third_party = tmp_path / "third-party.sqlite"
    with closing(sqlite3.connect(third_party)) as conn:
        conn.execute("CREATE TABLE notes(body TEXT)")
        conn.execute("INSERT INTO notes VALUES ('keep')")
        conn.commit()
    schema7 = tmp_path / "retired-schema7.sqlite"
    with closing(sqlite3.connect(schema7)) as conn:
        conn.execute("PRAGMA application_id = 0x46524248")
        conn.execute("PRAGMA user_version = 7")
        conn.execute("CREATE TABLE runs(run_id TEXT PRIMARY KEY)")
        conn.commit()
    for foreign in (text_file, empty_file, third_party, schema7):
        before = foreign.read_bytes()
        res = inspect.snapshot(closed_recording, foreign, overwrite=True)
        assert not res["ok"]
        assert (res["error"]["code"], res["error"]["reason"]) == ("invalid_request", "foreign_destination")
        assert foreign.read_bytes() == before
        assert not any(Path(str(foreign) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))

    # 8. Valid closed Evidattice target succeeds cleanly after refusals
    res_ok = inspect.snapshot(closed_recording, target, overwrite=True)
    assert res_ok["ok"] and res_ok["data"]["verified"] is True
    assert not list(tmp_path.glob(".evidattice-snapshot-*"))


def test_snapshot_overwrite_refuses_concurrent_target_swap(closed_recording, tmp_path, monkeypatch):
    import evidattice._snapshot as snapshot_module

    output = tmp_path / "swapped.sqlite"
    shutil.copyfile(closed_recording, output)
    original_backup = snapshot_module._backup
    foreign_payload = b"concurrently swapped foreign file"

    def swap_during_backup(ctx, staged):
        original_backup(ctx, staged)
        replacement = tmp_path / "replacement.tmp"
        replacement.write_bytes(foreign_payload)
        os.replace(replacement, output)

    monkeypatch.setattr(snapshot_module, "_backup", swap_during_backup)
    result = inspect.snapshot(closed_recording, output, overwrite=True)
    assert not result["ok"]
    assert (result["error"]["code"], result["error"]["reason"]) == ("invalid_request", "foreign_destination")
    assert output.read_bytes() == foreign_payload
    assert not list(tmp_path.glob(".evidattice-snapshot-*"))


@pytest.mark.parametrize("overwrite", [False, True])
def test_snapshot_refuses_trailing_separator_and_directory_targets(closed_recording, tmp_path, overwrite):
    existing_dir = tmp_path / "existing-dir"
    existing_dir.mkdir()
    missing_dir = tmp_path / "new-dir"
    for target in (str(missing_dir) + os.sep, str(missing_dir) + "/", str(existing_dir), str(existing_dir) + os.sep, ".", ".."):
        result = inspect.snapshot(closed_recording, target, overwrite=overwrite)
        assert not result["ok"], (target, overwrite, result)
        assert (result["error"]["code"], result["error"]["reason"]) == ("invalid_request", "unsafe_destination"), (target, result)
    assert not missing_dir.exists()
    assert existing_dir.is_dir() and list(existing_dir.iterdir()) == []
    assert not list(tmp_path.glob(".evidattice-snapshot-*"))
