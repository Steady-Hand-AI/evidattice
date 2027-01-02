"""Installed evidattice/module/API parity, strict errors and exact-cardinality selection."""
from contextlib import closing
import importlib.metadata
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys

import pytest
import pytest_check as check

from evidattice import Recorder, inspect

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
    assert mcp.returncode == 3 and not mcp.stdout
    assert "Selected recording" not in mcp.stderr
    refused = _installed(cwd, "snapshot", path, folder)
    assert not json.loads(refused.stdout)["ok"] and refused.stderr == ""
    assert {p.name for p in folder.iterdir()} == {"usable.sqlite", "broken.sqlite"}


def test_python_readers_and_demo_output_directory_parity(command_recording):
    path, symbols, cwd = command_recording
    folder = cwd / "py_recordings"
    folder.mkdir()
    older = folder / "older.sqlite"
    newer = folder / "newer.sqlite"
    shutil.copyfile(path, older)
    shutil.copyfile(path, newer)
    os.utime(older, (100, 100))
    os.utime(newer, (200, 200))
    (folder / "z_symlink.sqlite").symlink_to(path)
    (folder / "sub.sqlite").mkdir()

    with closing(sqlite3.connect(newer.as_uri() + "?mode=ro", uri=True)) as db:
        artifact = db.execute("SELECT prompt_ref FROM turns WHERE turn_id=?", (symbols["T1"],)).fetchone()[0]

    folder_slash = str(folder) + os.sep
    assert inspect.runs(folder) == inspect.runs(newer)
    assert inspect.runs(folder_slash) == inspect.runs(newer)
    assert inspect.check(folder) == inspect.check(newer)
    assert inspect.find_turns(folder) == inspect.find_turns(newer)
    assert inspect.explain(folder, symbols["R"], symbols["T1"]) == inspect.explain(newer, symbols["R"], symbols["T1"])
    assert inspect.diagnose(folder) == inspect.diagnose(newer)
    assert inspect.payload(folder, symbols["R"], artifact) == inspect.payload(newer, symbols["R"], artifact)
    assert inspect.slice(folder, symbols["R"], symbols["R0"]) == inspect.slice(newer, symbols["R"], symbols["R0"])
    assert inspect.query(folder, "SELECT count(*) FROM events") == inspect.query(newer, "SELECT count(*) FROM events")
    assert inspect.gate(folder) == inspect.gate(newer)

    snap_copy = cwd / "py-dir-copy.sqlite"
    snap = inspect.snapshot(folder, snap_copy)
    assert snap["ok"] and snap["data"]["output_path"] == str(snap_copy.resolve())
    assert not inspect.snapshot(newer, folder)["ok"]

    empty = cwd / "empty_dir"
    empty.mkdir()
    empty_runs = inspect.runs(empty)
    assert not empty_runs["ok"] and empty_runs["error"]["reason"] == "no_recordings"

    # CLI demo --output supports nonexistent trailing-slash and existing directories.
    cli = Path(sys.executable).with_name("evidattice")
    demo_dir = cwd / "demo_out"
    res = subprocess.run([str(cli), "demo", "--output", str(demo_dir) + os.sep],
                         cwd=cwd, capture_output=True, text=True, timeout=20, check=True)
    demo_db = demo_dir / "evidattice-demo.sqlite"
    assert demo_db.is_file() and str(demo_db.resolve()) in res.stdout
    assert inspect.gate(demo_dir)["data"]["status"] == "pass"

    mcp = _installed(cwd, "mcp", str(demo_dir) + os.sep)
    assert mcp.returncode == 3 and not mcp.stdout and "Selected recording" not in mcp.stderr


def test_directory_and_readers_inspect_behavior_recording_directly(tmp_path):
    cwd = (tmp_path / "outside-checkout").resolve()
    cwd.mkdir()
    directory = cwd / "recordings"
    directory.mkdir()
    behavior = behavior_recording(directory / "behavior.sqlite")
    selected = "Selected recording: " + json.dumps(str(behavior.resolve())) + "\n"

    runs = _installed(cwd, "runs", directory)
    assert runs.returncode == 0 and runs.stderr == selected, runs
    runs_data = json.loads(runs.stdout)
    assert runs_data == inspect.runs(behavior)
    assert len(runs_data["data"]["items"]) == 1 and runs_data["data"]["items"][0]["close_state"] == "clean"

    turns = _installed(cwd, "turns", directory)
    assert turns.returncode == 0 and turns.stderr == selected
    turns_data = json.loads(turns.stdout)["data"]["items"]
    assert len(turns_data) == 1 and turns_data[0]["turn"]["dataset_item_id"] == "fixture-scenario"

    explained = _installed(cwd, "explain", behavior, "--last")
    assert explained.returncode == 0 and explained.stderr == ""
    assert json.loads(explained.stdout)["data"]["counts"]["events"] == 3

    sql = _installed(cwd, "sql", behavior, "SELECT count(*) FROM operations")
    assert sql.returncode == 0 and json.loads(sql.stdout)["data"]["rows"] == [[0]]

    copy = cwd / "behavior-copy.sqlite"
    snap = _installed(cwd, "snapshot", directory, copy)
    assert snap.returncode == 0 and snap.stderr == selected
    assert inspect.runs(copy)["data"] == inspect.runs(behavior)["data"]

    for cmd, extra in (("runs", []), ("check", []), ("doctor", []),
                       ("turns", []), ("explain", ["--last"]), ("gate", [])):
        text_out = _installed(cwd, cmd, behavior, *extra, "--text")
        json_out = _installed(cwd, cmd, behavior, *extra, "--json")
        assert text_out.returncode == 0 and json_out.returncode == 0, (cmd, text_out, json_out)
        assert json.loads(json_out.stdout)["ok"] is True
        if cmd == "runs":
            assert "Run null" not in text_out.stdout and runs_data["data"]["items"][0]["run_id"] in text_out.stdout
        elif cmd == "turns":
            assert 'outcome="returned"' in text_out.stdout
            assert 'dataset_item="fixture-scenario"' in text_out.stdout
        elif cmd == "explain":
            assert 'outcome="returned"' in text_out.stdout
            assert 'dataset_item="fixture-scenario"' in text_out.stdout
            assert "Host event " in text_out.stdout
            assert "Use --model-call ID for call detail" not in text_out.stdout
        elif cmd == "check":
            assert "CHECK STATUS: PASS" in text_out.stdout
        elif cmd == "gate":
            assert text_out.stdout.startswith("VERDICT: PASS")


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
    ordinary_last = _installed(tmp_path, "turns", path, "--last")
    assert json.loads(ordinary_last.stdout)["data"]["items"] == []
    latest = _installed(tmp_path, "turns", path, "--text", "--last")
    assert latest.returncode == 0, latest
    assert "MCP-only" in latest.stdout and "CUTOFF" not in latest.stdout
    assert "Operation " in latest.stdout
    assert starts[1].operation_id in latest.stdout and starts[0].operation_id not in latest.stdout
    for selector in (["--host-outcome", "returned"], ["--last", "--host-outcome", "returned"], ["--cursor", "invalid"]):
        filtered = _installed(tmp_path, "turns", path, "--text", *selector)
        assert "Operation " not in filtered.stdout
    doctor = _installed(tmp_path, "doctor", path)
    assert doctor.returncode == 0 and "MCP-only" in doctor.stdout
    assert all(item.event_id in doctor.stdout for item in starts)
    assert '"name": "another"' in doctor.stdout and '"status": "ok"' in doctor.stdout
    diag = inspect.diagnose(path, run)
    unattr = [item for item in diag["data"]["diagnostics"] if item["code"] == "unattributed_operation"]
    assert [(item["location"]["operation_id"], item["location"]["name"], item["location"]["status"]) for item in unattr] == [
        (starts[0].operation_id, "synthetic\x1b[31m\u009b", "ok"),
        (starts[1].operation_id, "another", "ok"),
    ]


def test_installed_demo_uses_fresh_paths_and_real_gate_exits(tmp_path):
    parent = tmp_path / "recording parent's folder"
    parent.mkdir()
    cli = Path(sys.executable).with_name("evidattice")
    version = subprocess.run([str(cli), "--version"], cwd=tmp_path, capture_output=True,
                             text=True, timeout=20, check=True)
    assert version.stdout == "evidattice 0.6.0\n"
    generated = []
    for command in ([sys.executable, "-I", "-B", "-m", "evidattice.demo"], [str(cli), "demo"]):
        demo = subprocess.run([*command, "--output-dir", str(parent)], cwd=tmp_path,
                              capture_output=True, text=True, timeout=20, check=True)
        assert "Synthetic controlled observations" in demo.stdout
        assert "attempt.call" in demo.stdout and "--answers mcp" in demo.stdout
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
                                             (["--version"], "0.6.0")], ids=["help", "command-help", "version"])
def test_installed_help_and_version_remain_human_text(tmp_path, entry, options, needle):
    process = subprocess.run(_argv(entry) + options, cwd=tmp_path, capture_output=True, text=True, timeout=10)
    check.equal(process.returncode, 0, msg="Explicit help/version is successful human-facing discovery.")
    check.is_in(needle, process.stdout, msg="Human discovery contains the requested assigned command or exact version.")
    check.is_false(process.stdout.lstrip().startswith("{"), msg="Help/version follows the separate text convention instead of a JSON result.")
    check.equal(process.stderr, "", msg="Help/version does not emit an error traceback.")


CLI_ERRORS = [
    (["unassigned-command"], "schema"), (["--no-content", "runs", "DB"], "schema"),
    (["runs"], "runs"), (["runs", "DB", "--json", "--text"], "runs"), (["check", "DB", "--acceptance"], "check"),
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
CLI_ERROR_IDS = ["unknown-command", "options-before-command", "missing-database", "conflicting-runs-format",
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


@pytest.mark.parametrize(("profile", "application_id"), [
    ("foreign", 0x51525354),
    ("retired_schema7", 0x46524248),
])
def test_installed_commands_refuse_nonlegacy_profiles(command_recording, profile, application_id):
    path, symbols, cwd = command_recording
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(f"PRAGMA application_id = {application_id}")
        if profile == "retired_schema7":
            connection.execute("PRAGMA user_version = 7")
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
        assert result["ok"] is False and result["data"] is None, result
        assert (result["error"]["code"], result["error"]["reason"]) == ("incompatible_schema", "schema_application_id"), result

    detail = _installed(cwd, "explain", path, "--run", symbols["R"], "--turn", symbols["T1"],
                        "--model-call", symbols["M0"], "--text")
    assert detail.returncode == 3 and detail.stderr == ""
    assert "Inspection unavailable: incompatible_schema" in detail.stdout
    assert symbols["R"] not in detail.stdout and symbols["M0"] not in detail.stdout
    assert path.read_bytes() == before
    assert not output.exists() and not list(cwd.glob(".evidattice-snapshot-*"))


def test_selected_call_explain_refuses_incompatible_overview(command_recording, capsys, monkeypatch):
    from evidattice.cli import main

    legacy, symbols, cwd = command_recording
    retired = cwd / "retired-schema7.sqlite"
    with closing(sqlite3.connect(retired)) as connection:
        connection.execute("PRAGMA application_id = 0x46524248")
        connection.execute("PRAGMA user_version = 7")
        connection.execute("CREATE TABLE runs(run_id TEXT PRIMARY KEY)")
        connection.commit()
    original = inspect.explain
    calls = []

    def explain(path, run_id, turn_id, model_call_id=None, **options):
        # A schema change is visible only on the independent overview read.
        actual = path if model_call_id is not None else retired
        result = original(actual, run_id, turn_id, model_call_id, **options)
        calls.append((result["ok"], result["error"]))
        return result

    monkeypatch.setattr(inspect, "explain", explain)
    monkeypatch.setattr(sys, "argv", ["evidattice", "explain", str(legacy), "--run", symbols["R"],
                                      "--turn", symbols["T1"], "--model-call", symbols["M0"], "--text"])
    assert main() == 3
    output = capsys.readouterr()
    assert calls[0] == (True, None) and len(calls) == 2
    assert calls[1][0] is False and calls[1][1]["code"] == "incompatible_schema"
    assert calls[1][1]["reason"] == "schema_application_id"
    assert output.err == "" and "Inspection unavailable: incompatible_schema" in output.out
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
    check.equal(observed["version"], "0.6.0", msg="The subprocess exercises this release version.")
    check.equal(importlib.metadata.version("evidattice"), observed["version"],
                msg="The direct Python test and isolated CLI probe identify the same installed version.")


@pytest.mark.parametrize("args,operation,expected_format", [
    (["runs", "DIR", "--limit", "0"], "runs", "mfr.inspect/1"),
    (["turns", "DIR", "--capture-state", "bogus"], "find_turns", "mfr.inspect/1"),
    (["turns", "DIR", "--last", "--cursor", "abc"], "find_turns", "mfr.inspect/1"),
    (["check", "DIR", "--expect", "model,invalid"], "check", "mfr.inspect/1"),
    (["gate", "DIR", "--min-turns", "0"], "gate", "mfr.inspect/1"),
    (["gate", "DIR", "--expect", "model"], "gate", "mfr.inspect/1"),
    (["doctor", "DIR", "--limit", "0", "--json"], "diagnose", "mfr.diagnose/1"),
    (["explain", "DIR", "--turn", ""], "explain", "mfr.inspect/1"),
    (["payload", "DIR", "art", "--offset", "-1"], "payload", "mfr.inspect/1"),
    (["slice", "DIR", "ev", "--max-depth", "13"], "slice", "mfr.inspect/1"),
    (["sql", "DIR", "SELECT 1", "--params", "{"], "query", "mfr.inspect/1"),
    (["snapshot", "DIR", "OUT", "--timeout", "0"], "snapshot", "mfr.inspect/1"),
    (["snapshot", "DIR", "NEWDIR/"], "snapshot", "mfr.inspect/1"),
])
def test_cli_validates_scalar_flags_before_directory_selection(command_recording, args, operation, expected_format):
    path, _, cwd = command_recording
    empty_dir = cwd / "empty-dir"
    empty_dir.mkdir()
    valid_dir = cwd / "valid-dir"
    valid_dir.mkdir()
    shutil.copyfile(path, valid_dir / "rec.sqlite")
    for folder in (empty_dir, valid_dir):
        rewritten = [
            str(folder) if token == "DIR"
            else str(cwd / "out.sqlite") if token == "OUT"
            else str(cwd / "new-dir") + os.sep if token == "NEWDIR/"
            else token
            for token in args
        ]
        process = _installed(cwd, *rewritten)
        assert process.returncode == 1, (folder, rewritten, process.stdout, process.stderr)
        assert process.stderr == "", (folder, rewritten, process.stderr)
        result = json.loads(process.stdout)
        assert result["ok"] is False and result["operation"] == operation
        assert result["format"] == expected_format
        assert result["error"]["code"] == "invalid_request"
        assert not (cwd / "new-dir").exists()


def test_directory_selection_deduplicates_selected_recording_in_text_mode(command_recording):
    path, _, cwd = command_recording
    folder = cwd / "text-dir"
    folder.mkdir()
    selected = folder / "rec.sqlite"
    shutil.copyfile(path, selected)
    expected_line = "Selected recording: " + json.dumps(str(selected.resolve()))

    # Text mode commands print Selected recording: once on stdout and keep stderr clean.
    for args in (
        ["doctor", folder],
        ["doctor", folder, "--text"],
        ["gate", folder, "--text"],
        ["check", folder, "--text"],
        ["turns", folder, "--text"],
        ["explain", folder, "--last", "--text"],
        ["runs", folder, "--text"],
    ):
        proc = _installed(cwd, *args)
        assert proc.stderr == "", (args, proc.stderr)
        assert proc.stdout.count("Selected recording:") == 1, (args, proc.stdout)
        assert expected_line in proc.stdout, (args, proc.stdout)

    # JSON mode keeps Selected recording: on stderr and compact JSON on stdout.
    for args in (["doctor", folder, "--json"], ["gate", folder]):
        proc = _installed(cwd, *args)
        assert proc.stderr == expected_line + "\n", (args, proc.stderr)
        assert "Selected recording:" not in proc.stdout
        assert json.loads(proc.stdout)["ok"] is True

    # Error path in text mode (corrupt file in directory) still prints Selected recording: once on stdout and empty stderr.
    bad_dir = cwd / "bad-text-dir"
    bad_dir.mkdir()
    bad_file = bad_dir / "broken.sqlite"
    bad_file.write_bytes(b"not a recording")
    bad_proc = _installed(cwd, "doctor", bad_dir)
    assert bad_proc.returncode == 3
    assert bad_proc.stderr == ""
    assert bad_proc.stdout.count("Selected recording:") == 1
    assert json.dumps(str(bad_file.resolve())) in bad_proc.stdout
