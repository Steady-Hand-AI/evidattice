"""The agent guide and README examples behave exactly as written.

Documented commands use this interpreter's installed package against the
first-use recording or the packaged synthetic demo. Guide examples and the
linked investigation examples state their exit codes as ``# exit N``.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys

import pytest
from pytest_check import check

import evidattice


ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "agent-guide.md"
README = ROOT / "README.md"
# docs/mcp-inspection.md: six default tools; payload access is a startup opt-in.
SPECIFIED_TOOLS = ("gate", "list_runs", "find_turns", "explain_turn", "trace_back", "summarize_problems")
ANNOTATED = re.compile(r"^(evidattice\s.+?)\s+#\s*exit\s+(\d+)\s*$")
FENCE = re.compile(r"^```([A-Za-z0-9_-]*)[^\n]*\n(.*?)^```[ \t]*$", re.S | re.M)
LINK = re.compile(r"\[[^\]\n]+\]\(([^)\s]+)\)")
TRIVIAL_CHILD = [sys.executable, "-I", "-c", "pass"]


def fenced(text, language):
    return [body for name, body in FENCE.findall(text) if name == language]


def guide_text():
    assert GUIDE.is_file(), "docs/agent-guide.md does not exist."
    return GUIDE.read_text(encoding="utf-8")


def section(text, anchor):
    headings_and_bodies = re.split(r"^## ([^\n]+)\n", text, flags=re.M)
    for heading, body in zip(headings_and_bodies[1::2], headings_and_bodies[2::2]):
        slug = re.sub(r"[^\w -]", "", heading.lower()).replace(" ", "-")
        if slug == anchor:
            return body
    pytest.fail(f"Markdown section #{anchor} does not exist.")


def guide_linked_section(filename, anchor):
    expected = f"{filename}#{anchor}"
    link = next((target for target in LINK.findall(guide_text()) if target == expected), None)
    assert link is not None, f"The agent guide links to {expected}."
    path, fragment = link.split("#", 1)
    return section((GUIDE.parent / path).read_text(encoding="utf-8"), fragment)


def investigation_examples():
    return guide_linked_section("inspection.md", "investigate-a-demo-recording")


def documented_commands(text):
    """Return (annotated, bare): runnable guide commands with and without an exit code."""
    annotated, bare = [], []
    for body in fenced(text, "sh"):
        for raw in body.splitlines():
            line = raw.strip()
            if not line.startswith("evidattice "):
                continue
            match = ANNOTATED.match(line)
            if match:
                annotated.append((line, shlex.split(match.group(1))[1:], int(match.group(2))))
            else:
                bare.append(line)
    return annotated, bare


def cli(arguments, cwd):
    return subprocess.run([sys.executable, "-I", "-B", "-m", "evidattice", *arguments], cwd=cwd,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)


def recordings_under(root):
    return sorted(Path(root).rglob("*.sqlite"))


def local_destination(documented, root):
    """Keep the documented leaf and its file-or-directory form under a private root."""
    directory = documented.endswith(("/", os.sep))
    return str(Path(root) / Path(documented.rstrip("/" + os.sep)).name) + ("/" if directory else "")


def proxy_vector(tokens, root):
    """Rebuild a documented proxy launch with a private destination and a trivial child."""
    start = tokens.index("proxy")
    separator = tokens.index("--", start)
    options = list(tokens[start + 1:separator])
    position = options.index("--record") + 1
    documented = options[position]
    options[position] = local_destination(documented, root)
    return ["proxy", *options, "--", *TRIVIAL_CHILD], documented


def launch_twice(vector, cwd):
    return [cli(vector, cwd) for _ in range(2)]


def check_records_every_launch(tokens, root, label):
    vector, documented = proxy_vector(tokens, root)
    runs = launch_twice(vector, root)
    check.equal([run.returncode for run in runs], [0, 0], msg=f"{label}: both launches run the child normally.")
    recordings = recordings_under(root)
    check.equal(len(recordings), 1,
                msg=f"{label}: two directory launches must append into one recording file "
                    f"(documented destination: {documented}).")
    if recordings:
        recording = recordings[0]
        check.equal(recording.name, "evidattice.sqlite",
                    msg=f"{label}: directory launches must resolve to evidattice.sqlite.")
        check.is_false(any(Path(str(recording) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")),
                       msg=f"{label}: closed multi-run recording must leave no SQLite sidecars.")
        with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            states = db.execute("SELECT close_state FROM runs").fetchall()
        check.equal(states, [("clean",), ("clean",)],
                    msg=f"{label}: two launches must record two clean runs.")
    check.is_false(any("recording_unavailable" in run.stderr for run in runs),
                   msg=f"{label}: no launch may silently lose recording.")


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    parent = tmp_path_factory.mktemp("agent-guide-demo")
    origin = subprocess.run([sys.executable, "-I", "-B", "-c", "import evidattice; print(evidattice.__file__)"],
                            cwd=parent, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert origin.stdout.strip() == evidattice.__file__, "Child commands must load the same installed package."
    made = subprocess.run([sys.executable, "-I", "-B", "-m", "evidattice.demo", "--output-dir", str(parent)],
                          cwd=parent, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert made.returncode == 0, made.stderr
    recording = parent / "evidattice-demo.sqlite"
    assert recording.is_file()
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        runs_by_case = dict(db.execute(
            "SELECT json_extract(environment_json, '$.demo_case'), run_id FROM runs"
        ).fetchall())
    assert set(runs_by_case) == {"faithful", "mutated", "incomplete", "mixed"}
    return recording, runs_by_case


def resolved(arguments, demo):
    recording, runs_by_case = demo
    mapping = {
        "$DEMO": str(recording),
        "$FAITHFUL": runs_by_case["faithful"],
        "$MUTATED": runs_by_case["mutated"],
        "$INCOMPLETE": runs_by_case["incomplete"],
        "$MIXED": runs_by_case["mixed"],
    }
    bound = []
    for argument in arguments:
        for key, value in mapping.items():
            argument = argument.replace(key, value)
        bound.append(argument)
    return bound


def run_guide_block(root, block, expected_exit=0):
    python_bin = Path(sys.executable).parent
    assert (python_bin / "evidattice").is_file(), "The active environment has an installed CLI."
    env = os.environ.copy()
    for name in ("PYTHONHOME", "PYTHONPATH", "PYTHONOPTIMIZE"):
        env.pop(name, None)
    env.update(PATH=f"{python_bin}{os.pathsep}{env.get('PATH', '')}", TMPDIR=str(root), PYTHONNOUSERSITE="1")
    origin = subprocess.check_output(["python", "-IB", "-c", "import evidattice; print(evidattice.__file__)"],
                                     cwd=root, env=env, text=True)
    assert origin.strip() == evidattice.__file__
    result = subprocess.run(["sh", "-e"], cwd=root, env=env, input=block, capture_output=True,
                            text=True, timeout=60)
    assert result.returncode == expected_exit, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="module")
def first_use(tmp_path_factory):
    root = tmp_path_factory.mktemp("agent-guide-first-use")
    blocks = fenced(section(guide_text(), "record-and-inspect-your-code"), "sh")
    assert blocks, "The guide supplies a runnable first-use shell block."
    output = run_guide_block(root, "\n".join(blocks))
    recordings = recordings_under(root)
    assert len(recordings) == 1, "The first-use block leaves one new recording."
    return recordings[0], output


@pytest.mark.parametrize("passes", [True, False], ids=["as-written", "failing-assertion"])
def test_pytest_walkthrough_records_the_native_call(tmp_path, passes):
    text = section(guide_text(), "record-a-test-with-pytest")
    install, command, query = fenced(text, "sh")
    assert "python -m pip install pytest==9.2.0" in install
    source, = fenced(text, "python")
    assert source.strip() == "def test_quantity():\n    assert sum([2, 3]) == 5"
    assert shlex.split(command) == ["python", "-m", "pytest",
                                    "--evidattice-recording=run.sqlite", "test_stock.py"]
    assert "mode=ro" in query
    if not passes:
        source = source.replace("== 5", "== 6")
    (tmp_path / "test_stock.py").write_text(source, encoding="utf-8")
    code, outcome, state = (0, "passed", "ok") if passes else (1, "failed", "error")
    native = run_guide_block(tmp_path, "python -m pytest test_stock.py", code)
    assert not recordings_under(tmp_path)
    captured = run_guide_block(tmp_path, command, code)
    assert f"1 {outcome}" in native and f"1 {outcome}" in captured

    recording = tmp_path / "run.sqlite"
    copy = tmp_path / "detached.sqlite"
    shutil.copyfile(recording, copy)
    with closing(sqlite3.connect(copy.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("PRAGMA application_id").fetchone() == (0,)
        assert db.execute("PRAGMA user_version").fetchone() == (6,)
        assert db.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]
        (run, turn_id, host_outcome), = db.execute(
            "SELECT run_id, turn_id, host_outcome FROM turns WHERE dataset_item_id='test_stock.py::test_quantity'"
        )
        assert host_outcome == outcome
        expected = (run, turn_id, state)
        assert db.execute("SELECT run_id, turn_id, state FROM events "
                          "WHERE source_id='evidattice.pytest' AND kind='host.operation' "
                          "AND name='pytest.call'").fetchall() == [expected]
    assert run_guide_block(tmp_path, query).strip() == " ".join(expected)


def test_typed_measurements_can_be_read_without_pytest(tmp_path):
    text = section(guide_text(), "record-typed-behavior-facts")
    block, = fenced(text, "sh")
    expected, = fenced(text, "text")
    assert "mode=ro" in block
    output = run_guide_block(tmp_path, block)
    assert output == expected
    assert output.splitlines() == ["10.00", "subtotal present 10", "tax missing None"]
    recording, = recordings_under(tmp_path)
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (7,)
        assert db.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]
        rows = db.execute("SELECT metric_key, m.status, m.value_type, value_text, reason "
                          "FROM measurements m JOIN metric_definitions USING (definition_id) ORDER BY metric_key")
        assert rows.fetchall() == [("subtotal", "present", "decimal", "10", None),
                                   ("tax", "missing", "decimal", None, "missing_measurement")]


def test_cli_quickstart_reads_the_demo(tmp_path):
    text = section((GUIDE.parent / "inspection.md").read_text(encoding="utf-8"), "cli")
    blocks = fenced(text, "sh")
    assert blocks, "The CLI section has a runnable demo."
    output = run_guide_block(tmp_path, blocks[0])
    assert "VERDICT: PASS" in output
    assert "No diagnostic items" in output
    result = json.loads(output.splitlines()[-1])
    assert result["ok"] is True and result["format"] == "mfr.diagnose/1"


def test_guide_observes_committed_rows_and_truncation(tmp_path):
    text = guide_text()
    walkthrough = section(text, "observe-committed-rows-with-schema-7")
    block, = fenced(walkthrough, "sh")
    expected, = fenced(walkthrough, "text")
    output = run_guide_block(tmp_path, block)
    assert output == expected
    root, = tmp_path.glob("widgets-*")
    lines = output.splitlines()

    def readonly(path):
        return closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True))

    assert not list(root.glob("*.sqlite-wal")) and not list(root.glob("*.sqlite-shm"))
    for n in (1, 2):
        for mode in ("off", "on"):
            assert f"N={n} {mode} return={n} committed={n}" in lines
            with readonly(root / f"{mode}-{n}.sqlite") as owner:
                assert owner.execute("SELECT item FROM ledger").fetchall() == [("widget",)] * n

        original = root / f"recording-{n}.sqlite"
        copy = root / f"copy-{n}.sqlite"
        assert not original.samefile(copy) and original.read_bytes() == copy.read_bytes()
        with readonly(copy) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (7,)
            assert db.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]
            measurement, = db.execute(
                "SELECT m.run_id, m.execution_id, m.witness_event_id, m.status, m.value_type, m.value_int, m.reason "
                "FROM measurements m JOIN metric_definitions d USING (definition_id) "
                "WHERE d.namespace='adapter' AND d.metric_key='state.rows' "
                "AND m.origin='observed' AND m.source_id='adapter.state'"
            )
            coverage, = db.execute(
                "SELECT status, reason, predicate_json FROM coverage WHERE source_id='adapter.state' "
                "AND run_id=? AND execution_id=? AND completion_event_id=?", measurement[:3]
            )
            assert json.loads(coverage[2])["limit"] == 1
            if n == 1:
                assert coverage[:2] == ("complete", None)
                assert measurement[3:] == ("present", "int", 1, None)
                assert type(measurement[5]) is int
                assert "schema 7 adapter.state observed state.rows complete present int 1 NULL" in lines
            else:
                assert coverage[:2] == ("partial", "state_read_truncated")
                assert measurement[3:] == ("missing", "int", None, "state_read_truncated")
                assert "schema 7 adapter.state observed state.rows partial missing int NULL state_read_truncated" in lines


def test_first_use_preserves_the_result_and_reopens_the_new_recording(first_use, tmp_path):
    recording, output = first_use
    assert "subtotal: 5" in output.splitlines(), "The documented host result is visible."
    runs = next(json.loads(line) for line in output.splitlines() if line.startswith("{"))
    assert runs["ok"] and runs["operation"] == "runs", "The documented CLI command read the new file."
    run, = runs["data"]["items"]
    assert run["close_state"] == "clean"
    assert not Path(str(recording) + "-wal").exists() and not Path(str(recording) + "-shm").exists()

    turns = cli(["turns", str(recording), "--run", run["run_id"]], tmp_path)
    assert turns.returncode == 0, turns.stderr
    item, = json.loads(turns.stdout)["data"]["items"]
    assert item["turn"]["host_outcome"] == "returned"
    assert item["turn"]["capture_state"] == "complete"


def test_every_documented_command_returns_its_documented_exit_code(demo, first_use, tmp_path):
    """An agent gets the stated exit code from guide and linked investigation commands."""
    annotated, bare = documented_commands(guide_text() + "\n" + investigation_examples())
    check.equal(bare, [], msg="Every evidattice command in the example sh blocks states its exit code as '# exit N'.")
    assert annotated, "The guide and linked investigation document runnable evidattice commands."
    recording, _ = first_use
    variables = {"$RECORDING": str(recording), "$demo_parent": str(tmp_path)}
    for line, arguments, expected in annotated:
        bound = []
        for argument in resolved(arguments, demo):
            for key, value in variables.items():
                argument = argument.replace(key, value)
            bound.append(argument)
        result = cli(bound, tmp_path)
        check.equal(result.returncode, expected, msg=f"Documented exit code is wrong for: {line}")


def test_guide_demonstrates_every_verdict_and_the_non_verdict_commands():
    """The guide shows PASS, FAIL and UNKNOWN, and that check/doctor are not verdicts."""
    annotated, _ = documented_commands(guide_text() + "\n" + investigation_examples())

    def target(arguments):
        database = next((argument for argument in arguments if argument == "$DEMO" or argument.startswith("$DEMO/")), None)
        if database is None:
            return None
        run = arguments[arguments.index("--run") + 1] if "--run" in arguments else None
        return (database, run)

    gates = [(target(arguments), expected) for _, arguments, expected in annotated if arguments[:1] == ["gate"]]
    check.is_true({0, 2, 4} <= {expected for _, expected in gates},
                  msg="The guide runs a gate that passes (0), one that fails (2) and one that is unknown (4).")
    failing = {name for name, expected in gates if expected == 2 and name}
    for command in ("doctor", "check"):
        quiet = {target(arguments) for _, arguments, expected in annotated
                 if arguments[:1] == [command] and expected == 0}
        check.is_true(bool(failing & quiet),
                      msg=f"The guide runs `{command}` exiting 0 on a recording whose gate fails, "
                          "so a reader sees that only gate gives the verdict.")
    for command in ("runs", "turns", "explain"):
        check.is_true(any(arguments[:1] == [command] for _, arguments, _ in annotated),
                      msg=f"The guide runs `{command}` as a step of the investigation procedure.")


def test_exit_code_table_matches_the_installed_contract(tmp_path):
    """The guide's exit-code table equals what the installed tool declares."""
    text = guide_text()
    section = re.search(r"^#+[^\n]*exit codes[^\n]*\n(.*?)(?=^#+ |\Z)", text, re.S | re.M | re.I)
    assert section, "The guide has an 'Exit codes' section."
    rows = {}
    for line in section.group(1).splitlines():
        if line.lstrip().startswith("|"):
            cells = [cell.strip().strip("`") for cell in line.strip().strip("|").split("|")]
            if cells and cells[0].isdigit():
                rows[int(cells[0])] = " ".join(cells[1:]).lower()
    contract = json.loads(cli(["schema"], tmp_path).stdout)["data"]
    declared = (list(contract["errors"].values()) + list(contract["gate_statuses"]["exits"].values())
                + list(contract["check_statuses"]["exits"].values()))
    assert all(type(code) is int for code in declared), "The contract declares integer exit codes."
    check.equal(set(rows), set(declared) | {0, 130},
                msg="The table lists exactly the declared exit codes plus success (0) and interrupt (130).")
    for status, code in contract["gate_statuses"]["exits"].items():
        check.is_in(status, rows.get(code, ""), msg=f"The row for exit {code} names the gate status '{status}'.")


def test_mcp_procedure_names_every_specified_tool():
    """The MCP procedure names each tool an agent will be offered."""
    text = guide_linked_section("mcp-inspection.md", "investigate-over-mcp")
    for tool in SPECIFIED_TOOLS:
        check.is_true(f"`{tool}`" in text, msg=f"The guide names the MCP tool {tool}.")
    check.is_true("`read_payload`" in text, msg="The guide names the opt-in payload tool.")
    check.is_true("--allow-content" in text, msg="The guide states how payload access is enabled.")


def test_host_configuration_block_records_every_launch(tmp_path):
    """The copy-paste host configuration is valid and keeps recording across launches."""
    text = guide_linked_section("mcp-inspection.md", "record-a-server-with-the-proxy")
    config, = (json.loads(body) for body in fenced(text, "json") if "mcpServers" in body)
    proxy, = config["mcpServers"].values()
    check_records_every_launch([proxy["command"], *proxy["args"]], tmp_path, "Guide proxy entry")


def test_readme_proxy_example_records_every_launch(tmp_path):
    """The README proxy command, launched twice like a host does, records twice."""
    lines = [line.strip() for line in README.read_text(encoding="utf-8").splitlines()
             if line.strip().startswith("evidattice proxy ")]
    assert lines, "The README shows an evidattice proxy command."
    check_records_every_launch(shlex.split(lines[0]), tmp_path, "README proxy example")


def test_readme_recorder_fragment_survives_a_restart_and_shows_strict(tmp_path):
    """Run the literal setup twice, each time in a new host process."""
    host = section(README.read_text(encoding="utf-8"), "record-from-your-host")
    setup, = fenced(host, "python")
    assert 'AgentRecorder("recordings/", strict=True)' in setup
    for _ in range(2):
        run_guide_block(tmp_path, f"python -IB - <<'PY'\n{setup}\nPY")
    recordings = recordings_under(tmp_path / "recordings")
    assert len(recordings) == 1
    path = recordings[0]
    assert path.name == "evidattice.sqlite"
    assert not any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (6,)
        assert db.execute("SELECT close_state FROM runs").fetchall() == [("clean",), ("clean",)]


def test_readme_routes_schema_seven_to_closed_file_queries_before_the_demo():
    readme = README.read_text(encoding="utf-8")
    check.less(len(readme.split()), 1296)
    start, demo = readme.split("## Try the schema 6 demo")
    assert "evidattice demo" in demo
    for term in ("pytest", "BehaviorRecorder", "schema 7", "closed", "read-only", "SQLite"):
        check.is_in(term, start)
    for anchor in ("record-a-test-with-pytest", "record-typed-behavior-facts"):
        assert any(link.endswith(f"/docs/agent-guide.md#{anchor}") for link in LINK.findall(start))
        assert "mode=ro" in section(guide_text(), anchor)


def test_guide_is_reachable_from_the_readme():
    readme = README.read_text(encoding="utf-8")
    linked = set(LINK.findall(readme))
    docs = "https://github.com/Steady-Hand-AI/evidattice/blob/0.5.28/docs/"
    for target in ("agent-guide.md#record-a-test-with-pytest", "agent-guide.md#record-typed-behavior-facts",
                   "mcp-inspection.md#configure-a-host", "inspection.md#cli",
                   "easy-integration.md#model-calls-and-mcp-tools",
                   "easy-integration.md#complete-sdk-free-host-example"):
        assert docs + target in linked
    for text in (readme, section(guide_text(), "install")):
        first = fenced(text, "sh")[0].splitlines()
        assert "python -m pip install evidattice==0.5.28" in first


def test_guide_shows_real_gate_output_and_stays_short(demo, tmp_path):
    """The guide shows real output and is small enough to load whole."""
    text = guide_text()
    annotated, _ = documented_commands(text)
    samples = "\n".join(fenced(text, "text"))
    shown = []
    for _, arguments, _ in annotated:
        if arguments[:1] == ["gate"] and "--text" in arguments:
            first = cli(resolved(arguments, demo), tmp_path).stdout.splitlines()[:1]
            if first and first[0] in samples:
                shown.append(first[0])
    check.is_true(bool(shown), msg="A documented `gate --text` command is shown with its real first output line.")
    check.less_equal(len(text.split()), 2000, msg="The guide stays at or under 2,000 words.")
