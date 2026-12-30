"""Command-line errors, help and gate text tell the reader what to do.

Every command runs in a child of this interpreter against the packaged
synthetic demo, and only public output is asserted.
"""
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys

import pytest
from pytest_check import check

import evidattice


VALUE_SENTINEL = "VALUE_SENTINEL_5e1f"
TYPO_SENTINEL = "--zz-typo-sentinel-77b3"
GATE = ["--expect", "model,host,mcp", "--min-answer-occurrences", "1"]
HELP_COMMANDS = ("runs", "check", "turns", "explain", "doctor", "payload", "slice", "sql",
                 "schema", "snapshot", "gate", "mcp", "demo", "proxy")
ENVELOPE_KEYS = {"format", "operation", "ok", "scope", "data", "unknowns", "cutoffs", "diagnostics_omitted",
                 "error", "untrusted_content"}
ACTIVITY = ("turns", "model_requests", "model_responses", "decisions", "tool_calls", "answer_occurrences")


def cli(arguments, cwd, module="evidattice"):
    environment = {**os.environ, "COLUMNS": "200"}
    return subprocess.run([sys.executable, "-I", "-B", "-m", module, *map(str, arguments)], cwd=cwd, env=environment,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    parent = tmp_path_factory.mktemp("cli-messages-demo")
    origin = subprocess.run([sys.executable, "-I", "-B", "-c", "import evidattice; print(evidattice.__file__)"],
                            cwd=parent, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert origin.stdout.strip() == evidattice.__file__, "Child commands must load the same installed package."
    made = cli(["--output-dir", parent], parent, module="evidattice.demo")
    assert made.returncode == 0, made.stderr
    recording = parent / "evidattice-demo.sqlite"
    assert recording.is_file()
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        runs_by_case = dict(db.execute(
            "SELECT json_extract(environment_json, '$.demo_case'), run_id FROM runs"
        ).fetchall())
    assert set(runs_by_case) == {"faithful", "mutated", "incomplete", "mixed"}
    return recording, runs_by_case


def usage_error(arguments, cwd):
    result = cli(arguments, cwd)
    envelope = json.loads(result.stdout)
    check.equal(result.returncode, 1, msg=f"{arguments}: a usage error exits 1.")
    check.equal(result.stderr, "", msg=f"{arguments}: the error is the JSON on stdout, not stderr text.")
    check.is_true(envelope["ok"] is False, msg=f"{arguments}: the envelope reports failure.")
    check.equal((envelope["error"]["code"], envelope["error"]["reason"]), ("invalid_request", "invalid_cli"),
                msg=f"{arguments}: the error code and reason are unchanged.")
    for sentinel in (VALUE_SENTINEL, TYPO_SENTINEL):
        check.is_false(sentinel in result.stdout, msg=f"{arguments}: caller-supplied text is not echoed.")
    return envelope["error"]["message"]


def argument_entries(help_text):
    """(invocation, description) for each entry of the argument sections of argparse help."""
    entries, current, inside = [], None, False
    for line in help_text.splitlines():
        if re.match(r"^(positional arguments|options|optional arguments):$", line):
            inside, current = True, None
            continue
        if inside and line and not line.startswith(" "):
            inside = False
        if not inside or not line.strip():
            continue
        if re.match(r"^  \S", line):
            parts = re.split(r"\s{2,}", line.strip(), maxsplit=1)
            current = [parts[0], parts[1] if len(parts) > 1 else ""]
            entries.append(current)
        elif current is not None:
            current[1] = (current[1] + " " + line.strip()).strip()
    return [tuple(entry) for entry in entries]


def undocumented(help_text):
    return [invocation for invocation, description in argument_entries(help_text)
            if not invocation.startswith("-h") and len(description.split()) < 2]


def test_usage_errors_name_the_argument_and_do_not_echo_values(demo, tmp_path):
    """A wrong command line says which argument to fix."""
    recording, _ = demo
    message = usage_error(["turns"], tmp_path)
    check.is_true("database" in message, msg="A missing recording argument is named.")

    message = usage_error(["turns", recording, "--limit", VALUE_SENTINEL], tmp_path)
    check.is_true("--limit" in message, msg="An invalid value names its option.")

    message = usage_error(["turns", recording, TYPO_SENTINEL, "5"], tmp_path)
    check.is_true("unrecognized" in message.lower() or "unknown" in message.lower(),
                  msg="An option that does not exist is reported as unrecognized.")
    check.is_true("--limit" in message and "--last" in message,
                  msg="The message lists the options the command accepts.")

    message = usage_error(["explain", recording], tmp_path)
    check.is_true("--turn" in message and "--last" in message, msg="A missing selection names both alternatives.")

    message = usage_error(["turns", recording, "--tool-error", VALUE_SENTINEL], tmp_path)
    check.is_true("--tool-error" in message and "true" in message and "false" in message,
                  msg="An invalid choice names its option and the valid choices.")

    for arguments in ([VALUE_SENTINEL],):
        message = usage_error(arguments, tmp_path)
        check.is_true("gate" in message and "runs" in message and "turns" in message,
                      msg="A missing or unknown command lists the commands.")

    message = usage_error(["gate", recording, "--answers", VALUE_SENTINEL], tmp_path)
    check.is_true("evidattice gate FILE" in message and "--help" in message,
                  msg="The gate keeps its own usage message.")


def command_help(command, cwd):
    result = cli([command, "--help"], cwd)
    assert result.returncode == 0, command
    text, other = (result.stderr, result.stdout) if command == "proxy" else (result.stdout, result.stderr)
    assert not other and text.startswith(f"usage: evidattice {command} "), command
    return text


def test_every_option_has_help_and_each_command_states_exit_codes_and_an_example(demo, tmp_path):
    """Help alone is enough to use each command."""
    commands = re.search(r"\{([a-z,]+)\}", cli(["--help"], tmp_path).stdout)
    assert set(commands[1].split(",")) == set(HELP_COMMANDS)
    for command in HELP_COMMANDS:
        text = command_help(command, tmp_path)
        assert argument_entries(text), command
        check.equal(undocumented(text), [], msg=f"{command}: every argument has help text.")
        codes = next((line for line in text.splitlines() if line.strip().startswith("Exit codes:")), "")
        expected = {"gate": {0, 1, 2, 3, 4}, "check": {0, 1, 2, 3, 4}, "schema": {0, 1},
                    "demo": {0, 1, 2}, "proxy": {0, 1, 2, 127}}.get(command, {0, 1, 3})
        check.is_true(expected <= set(map(int, re.findall(r"\b\d+\b", codes))),
                      msg=f"{command}: help has an 'Exit codes:' line listing {sorted(expected)}.")
        if command == "proxy":
            check.is_true("child" in text and "signal" in text and "128" in text,
                          msg="Proxy help explains child exit and signal status.")
        check.is_true(any(line.strip().startswith("Example: evidattice " + command) for line in text.splitlines()),
                      msg=f"{command}: help has an 'Example: evidattice {command} ...' line.")


def run_mcp_example(arguments, cwd):
    if importlib.util.find_spec("mcp") is None:
        # The core suite runs without optional SDKs.
        result = cli(arguments, cwd)
        assert result.returncode == 1 and result.stdout == "" and "evidattice[mcp]" in result.stderr
        return

    from .test_mcp_agent_metadata import Session, tool_text

    current = Session(arguments, cwd)
    try:
        current.initialize()
        result, verdict = tool_text(current.request("tools/call", {"name": "gate", "arguments": {}}))
        assert not result.get("isError") and verdict["data"]["status"] == "pass"
    finally:
        current.close()
    assert current.process.returncode == 0


def test_every_help_example_runs_as_written(demo, tmp_path):
    """Each example works with real inputs, including both stdio commands."""
    recording, _ = demo
    overview = json.loads(cli(["explain", recording, "--last"], tmp_path).stdout)["data"]
    call = overview["calls"][0]
    detail = json.loads(cli(["explain", recording, "--last", "--model-call", call["model_call_id"]],
                            tmp_path).stdout)["data"]["detail"]
    placeholders = {
        "FILE": str(recording),
        "OUTPUT": str(tmp_path / "snapshot-copy.sqlite"),
        "REQUEST_EVENT_ID": call["request_event_ids"][0],
        "ARTIFACT_ID": next(event["payload_ref"] for event in detail["events"] if event.get("payload_ref")),
    }
    for command in HELP_COMMANDS:
        text = command_help(command, tmp_path)
        examples = [line.strip()[len("Example: "):] for line in text.splitlines()
                    if line.strip().startswith("Example: evidattice " + command)]
        assert examples, f"{command}: no example to run."
        arguments = [placeholders.get(token, token) for token in shlex.split(examples[0])[1:]]
        assert arguments[0] == command
        if command == "mcp":
            run_mcp_example(arguments, tmp_path)
            continue
        result = cli(arguments, tmp_path)
        check.equal(result.returncode, 0, msg=f"{command}: the help example exits 0: {examples[0]}")
        if command == "proxy":
            assert result.stdout == "" and "recording_path:" in result.stderr
            assert len(list(tmp_path.glob("recordings/*.sqlite"))) == 1
        else:
            assert result.stdout and result.stderr == "", command
            if command == "schema":
                assert json.loads(result.stdout)["operation"] == "schema"
            elif command == "demo":
                demo_file = tmp_path / "evidattice-demo.sqlite"
                assert demo_file.is_file()
                assert not any(Path(str(demo_file) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
                assert not list(tmp_path.glob("evidattice-demo-*"))
                with closing(sqlite3.connect(demo_file.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                    assert db.execute("SELECT count(*) FROM runs").fetchone() == (4,)


def test_proxy_forwards_stdout_and_child_status(tmp_path):
    child = [sys.executable, "-I", "-c", "print('{}'); raise SystemExit(7)"]
    result = cli(["proxy", "--", *child], tmp_path)
    assert (result.returncode, result.stdout, result.stderr) == (7, "{}\n", "")


def test_doctor_reports_directory_selection_separately_and_reuses_the_file(demo, tmp_path):
    recording, _ = demo
    selected = cli(["doctor", recording.parent, "--json"], tmp_path)
    assert selected.returncode == 0 and selected.stderr.startswith("Selected recording: ")
    file = json.loads(selected.stderr.removeprefix("Selected recording: "))
    assert file == str(recording)
    report = json.loads(selected.stdout)
    assert report["format"] == "mfr.diagnose/1"
    text = cli(["doctor", file], tmp_path)
    assert text.returncode == 0 and text.stderr == ""
    assert text.stdout.startswith("Run ") and report["scope"]["run_id"] in text.stdout


def test_demo_help_names_its_own_command(tmp_path):
    first = cli(["demo", "--help"], tmp_path).stdout.splitlines()[0]
    check.is_true(first.startswith("usage: evidattice demo"), msg="demo --help shows 'usage: evidattice demo'.")


def test_gate_text_prints_caveats_only_when_they_apply(demo, tmp_path):
    """A clean pass carries no warning text; real caveats stay."""
    recording, runs = demo
    faithful = cli(["gate", recording, "--run", runs["faithful"], *GATE, "--text"], tmp_path).stdout
    check.is_true(faithful.startswith("VERDICT: PASS"), msg="The faithful demo passes.")
    check.is_false("not verified" in faithful, msg="A pass with no excluded local answer has no forwarding caveat.")
    check.is_false("MCP-only proxy evidence" in faithful,
                   msg="A recording with model and host producers has no proxy-only caveat.")

    mixed = cli(["gate", recording, "--run", runs["mixed"], *GATE, "--answers", "mcp", "--text"], tmp_path).stdout
    check.is_true(mixed.startswith("VERDICT: PASS"), msg="The mixed demo passes with explicit MCP scope.")
    check.is_true("local forwarding is not verified" in mixed,
                  msg="An excluded local answer keeps the forwarding caveat.")

    recordings = tmp_path / "proxy-only"
    recordings.mkdir()
    launched = cli(["proxy", "--record", str(recordings) + "/", "--require-recording", "--",
                    sys.executable, "-I", "-c", "pass"], tmp_path)
    assert launched.returncode == 0, launched.stderr
    proxy_only = cli(["gate", next(recordings.glob("*.sqlite")), "--expect", "model,host,mcp",
                      "--min-tool-calls", "1", "--text"], tmp_path)
    check.equal(proxy_only.returncode, 2, msg="A proxy-only recording fails the host gate.")
    check.is_true("MCP-only proxy evidence cannot establish this verdict" in proxy_only.stdout,
                  msg="A recording without model and host producers keeps the proxy-only caveat.")


def test_gate_text_prints_each_unknown_once_and_shows_expected_and_actual(demo, tmp_path):
    """No repeated lines; the reader sees what was required and what was found."""
    recording, runs = demo
    for case, extra in (("incomplete", []), ("mixed", ["--answers", "mcp"])):
        text = cli(["gate", recording, "--run", runs[case], *GATE, *extra, "--text"], tmp_path).stdout
        unknown = [line for line in text.splitlines() if line.startswith("UNKNOWN:")]
        check.is_true(bool(unknown), msg=f"{case}: the unknown evidence is still reported.")
        check.equal(len(unknown), len(set(unknown)), msg=f"{case}: each UNKNOWN line is printed once.")

    arguments = ["gate", recording, "--run", runs["faithful"], *GATE]
    envelope = json.loads(cli(arguments, tmp_path).stdout)
    check.equal(set(envelope), ENVELOPE_KEYS, msg="The JSON envelope keys are unchanged.")
    lines = cli([*arguments, "--text"], tmp_path).stdout.splitlines()
    expected = next((line for line in lines if line.startswith("Expected:")), "")
    actual = next((line for line in lines if line.startswith("Actual:")), "")
    check.is_true(all(boundary in expected for boundary in ("model", "host", "mcp"))
                  and "answer_occurrences=1" in expected,
                  msg="An 'Expected:' line shows the required boundaries and minima.")
    for name in ACTIVITY:
        value = envelope["data"]["actual_activity"][name]
        assert type(value) is int
        check.is_true(re.search(rf"\b{name}={value}\b", actual) is not None,
                      msg=f"An 'Actual:' line shows {name}={value} from the same evaluation.")


def test_model_call_detail_keeps_its_label_and_drops_the_stale_hint(demo, tmp_path):
    """The second call is still called 2 in its own detail view."""
    recording, runs = demo
    calls = json.loads(cli(["explain", recording, "--run", runs["mutated"], "--last"], tmp_path).stdout)["data"]["calls"]
    second = calls[1]["model_call_id"]
    overview = cli(["explain", recording, "--run", runs["mutated"], "--last", "--text"], tmp_path).stdout
    assert f'Model call 2 "{second}"' in overview, "The overview labels the second call as 2."
    detail = cli(["explain", recording, "--run", runs["mutated"], "--last", "--model-call", second, "--text"], tmp_path).stdout
    check.is_true(f'Model call 2 "{second}"' in detail, msg="The detail view keeps the overview's label for the call.")
    check.is_false("Use --model-call ID for call detail" in detail,
                   msg="The detail view does not tell the reader to request the detail it is showing.")


def test_gate_runs_without_flags_and_states_its_policy(demo, tmp_path):
    """`evidattice gate FILE` is enough; the result says which policy was applied."""
    recording, runs = demo
    default_pass = cli(["gate", recording], tmp_path)
    assert default_pass.returncode == 0
    for name, code in (("faithful", 0), ("mutated", 2), ("incomplete", 4)):
        result = cli(["gate", recording, "--run", runs[name]], tmp_path)
        assert result.returncode == code, name
        expectations = json.loads(result.stdout)["data"]["expectations"]
        assert sorted(expectations["boundaries"]) == ["host", "mcp", "model"]
        assert expectations["min_activity"] == {"answer_occurrences": 1}
    explicit = cli(["gate", recording, "--expect", "model,host", "--min-turns", "1", "--min-decisions", "1"], tmp_path)
    expectations = json.loads(explicit.stdout)["data"]["expectations"]
    assert sorted(expectations["boundaries"]) == ["host", "model"]
    assert expectations["min_activity"] == {"turns": 1, "decisions": 1}


def test_no_arguments_prints_where_to_start(tmp_path):
    result = cli([], tmp_path)
    assert result.returncode == 0 and result.stderr == ""
    assert not result.stdout.lstrip().startswith("{")
    for expected in ("evidattice demo", "evidattice gate FILE", "evidattice mcp FILE", "--help"):
        assert expected in result.stdout, expected


@pytest.mark.parametrize("arguments", [[], ["--help"]])
def test_behavior_and_pytest_routes_precede_the_demo(arguments, tmp_path):
    from .test_agent_guide import guide_text, section

    result = cli(arguments, tmp_path)
    assert result.returncode == 0 and result.stderr == ""
    start, demo, _ = result.stdout.partition("evidattice demo")
    assert demo and "schema 6" in start and "read-only SQLite" in start
    assert "schema 7" not in result.stdout.lower()
    guide = f"https://github.com/Steady-Hand-AI/evidattice/blob/{evidattice.__version__}/docs/agent-guide.md#"
    for source, anchor in (("pytest", "record-a-test-with-pytest"),
                           ("BehaviorRecorder", "record-typed-behavior-facts")):
        assert source in start and guide + anchor in start.split()
        assert "mode=ro" in section(guide_text(), anchor)
    assert "schema 6" in result.stdout and "stderr" in result.stdout


def test_schema_and_gate_help_explain_discovery_and_policy(tmp_path):
    schema = command_help("schema", tmp_path)
    for word in ("diagnose", "find_turns", "last", "--help", "tools/list"):
        assert word in schema
    gate = command_help("gate", tmp_path)
    for word in ("inspect.gate", "expect", "min_activity", "positive", "turns"):
        assert word in gate


@pytest.mark.parametrize("command", ["gate", "turns", "explain", "doctor"])
@pytest.mark.parametrize("limit", [-1, 0, 1, 64, 1023, 1048577])
def test_rejected_byte_limit_cannot_hide_its_own_error(command, limit, demo, tmp_path):
    recording, _ = demo
    args = [command, recording, "--max-output-bytes", limit]
    if command == "explain":
        args.append("--last")
    if command != "doctor":
        args.append("--text")
    result = cli(args, tmp_path)
    assert result.returncode == 1 and result.stderr == ""
    assert "--max-output-bytes" in result.stdout and "1024" in result.stdout and "1048576" in result.stdout
    assert "CUTOFF" not in result.stdout and "VERDICT" not in result.stdout


def test_invalid_text_limit_is_readable_even_when_directory_selection_fails(tmp_path):
    args = ["gate", tmp_path, "--text", "--max-output-bytes"]
    invalid = cli([*args, 1], tmp_path)
    assert invalid.returncode == 1 and invalid.stderr == ""
    assert "--max-output-bytes" in invalid.stdout and "CUTOFF" not in invalid.stdout
    valid = cli([*args, 1024], tmp_path)
    assert valid.returncode == 3 and "no_recordings" in valid.stdout


@pytest.mark.parametrize("command", ["gate", "turns", "explain", "doctor"])
def test_byte_limit_json_parsing_and_valid_endpoints(command, demo, tmp_path):
    recording, _ = demo
    args = [command, recording]
    if command == "explain":
        args.append("--last")
    text_args = args if command == "doctor" else [*args, "--text"]
    json_args = [*args, "--json"] if command == "doctor" else args
    usage_error([*text_args, "--max-output-bytes", VALUE_SENTINEL], tmp_path)
    invalid = cli([*json_args, "--max-output-bytes", 0], tmp_path)
    assert invalid.returncode == 1 and invalid.stderr == ""
    envelope = json.loads(invalid.stdout)
    assert set(envelope) == ENVELOPE_KEYS and envelope["ok"] is False and envelope["data"] is None
    assert envelope["format"] == ("mfr.diagnose/1" if command == "doctor" else "mfr.inspect/1")
    assert envelope["error"]["code"] == "invalid_request"
    assert envelope["error"]["reason"] == "invalid_max_output_bytes"
    for limit in (1024, 1048576):
        output = cli([*text_args, "--max-output-bytes", limit], tmp_path)
        assert output.stderr == "" and 0 < len(output.stdout.encode()) <= limit
        if limit == 1024 and command != "gate":
            # The required intact demo data exceeds this valid budget.
            assert output.returncode == 1 and "limit_exceeded" in output.stdout
        else:
            assert output.returncode == 0
            assert output.stdout.startswith("VERDICT: PASS" if command == "gate" else "Run ")


def test_usage_error_is_json_even_where_the_command_prints_text(demo, tmp_path):
    recording, _ = demo
    for arguments in (["doctor", recording, VALUE_SENTINEL], ["turns", recording, "--text", VALUE_SENTINEL]):
        result = cli(arguments, tmp_path)
        error = json.loads(result.stdout)["error"]
        assert result.returncode == 1 and (error["code"], error["reason"]) == ("invalid_request", "invalid_cli")
        assert "accepts" in error["message"] and VALUE_SENTINEL not in result.stdout


def test_only_gate_text_collapses_repeated_unknown_lines(demo, tmp_path):
    recording, runs = demo
    envelope = json.loads(cli(["explain", recording, "--run", runs["mixed"], "--last"], tmp_path).stdout)
    text = cli(["explain", recording, "--run", runs["mixed"], "--last", "--text"], tmp_path).stdout
    assert len([line for line in text.splitlines() if line.startswith("UNKNOWN:")]) == len(envelope["unknowns"])
    gate = cli(["gate", recording, "--run", runs["mixed"], "--text"], tmp_path).stdout
    unknown = [line for line in gate.splitlines() if line.startswith("UNKNOWN:")]
    assert len(unknown) == len(set(unknown))

