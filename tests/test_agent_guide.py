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
AGENT_SETUP = ROOT / "docs" / "agent-setup.md"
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
        assert db.execute("PRAGMA application_id").fetchone() == (0,)
        assert db.execute("PRAGMA user_version").fetchone() == (6,)
        assert db.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]
        assert db.execute("SELECT count(*) FROM operations").fetchone() == (0,)
        rows = db.execute(
            "SELECT e.name, e.state, json_extract(e.details_json, '$.value_type'), "
            "json_extract(a.body_text, '$'), json_extract(e.details_json, '$.reason') "
            "FROM events e LEFT JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_id=e.payload_ref "
            "WHERE e.kind='host.measurement' ORDER BY e.name"
        )
        assert rows.fetchall() == [("subtotal", "present", "decimal", "10", None),
                                   ("tax", "missing", "decimal", None, "not calculated")]


def test_cli_quickstart_reads_the_demo(tmp_path):
    text = section((GUIDE.parent / "inspection.md").read_text(encoding="utf-8"), "cli")
    blocks = fenced(text, "sh")
    assert blocks, "The CLI section has a runnable demo."
    output = run_guide_block(tmp_path, blocks[0])
    assert "VERDICT: PASS" in output
    assert "No diagnostic items" in output
    result = json.loads(output.splitlines()[-1])
    assert result["ok"] is True and result["format"] == "mfr.diagnose/1"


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


def test_readme_routes_pytest_and_behavior_to_closed_file_queries_before_the_demo():
    readme = README.read_text(encoding="utf-8")
    start, demo = readme.split("## Try the schema 6 demo")
    assert "evidattice demo" in demo
    assert "schema 7" not in readme.lower()
    for term in ("pytest", "BehaviorRecorder", "schema 6", "closed", "read-only", "SQLite"):
        check.is_in(term, start)
    for anchor in ("record-a-test-with-pytest", "record-typed-behavior-facts"):
        assert any(link.endswith(f"/docs/agent-guide.md#{anchor}") for link in LINK.findall(start))
        assert "mode=ro" in section(guide_text(), anchor)


def test_guide_is_reachable_from_the_readme():
    readme = README.read_text(encoding="utf-8")
    linked = set(LINK.findall(readme))
    docs = "https://github.com/Steady-Hand-AI/evidattice/blob/0.6.0/docs/"
    for target in ("agent-guide.md#record-a-test-with-pytest", "agent-guide.md#record-typed-behavior-facts",
                   "mcp-inspection.md#configure-a-host", "inspection.md#cli",
                   "easy-integration.md#model-calls-and-mcp-tools",
                   "easy-integration.md#complete-sdk-free-host-example"):
        assert docs + target in linked
    for text in (readme, section(guide_text(), "install")):
        first = fenced(text, "sh")[0].splitlines()
        assert "python -m pip install evidattice==0.6.0" in first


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


def test_agent_setup_flagship_recipes_execute_and_pass_gate(tmp_path):
    """Flagship SDK-free recipes (including choice.refuse() and Lanes 3/4) run cleanly and pass gate."""
    text = AGENT_SETUP.read_text(encoding="utf-8")
    parts = re.split(r"^### ([^\n]+)\n", text, flags=re.M)
    recipes = dict(zip(parts[1::2], parts[2::2]))
    expected_prefixes = ("Recipe 1:", "Recipe 3:", "Recipe 4:", "Recipe 6:")
    ran = 0
    for prefix in expected_prefixes:
        heading = next((title for title in recipes if title.startswith(prefix)), None)
        assert heading is not None, f"docs/agent-setup.md is missing {prefix}"
        blocks = fenced(recipes[heading], "python")
        assert blocks, f"{heading} must contain a runnable Python block."
        for index, source in enumerate(blocks):
            workdir = tmp_path / f"{prefix.rstrip(':').lower().replace(' ', '-')}-{index}"
            workdir.mkdir()
            run_guide_block(workdir, f"python -IB - <<'PY'\n{source}\nPY")
            recordings = recordings_under(workdir)
            assert len(recordings) == 1, f"{heading} block {index} must create one recording."
            recording = recordings[0]
            assert recording.name == "evidattice.sqlite"
            assert not any(Path(str(recording) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
            with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                assert db.execute("PRAGMA application_id").fetchone() == (0,)
                assert db.execute("PRAGMA user_version").fetchone() == (6,)
                assert db.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]
            ran += 1
    assert ran == 5, "Expected Recipe 1 (1), Recipe 3 (1), Recipe 4 (2), and Recipe 6 / Lane 3 (1) blocks to execute."

    # Recipe 4 second block specifically uses AgentRecorder choice.refuse().
    recipe4_heading = next(title for title in recipes if title.startswith("Recipe 4:"))
    recipe4_blocks = fenced(recipes[recipe4_heading], "python")
    assert "choice.refuse()" in recipe4_blocks[1]

    # Recipe 7 (Lane 4): pytest + evidattice_scenario fixture + evidattice gate.
    recipe7_heading = next((title for title in recipes if title.startswith("Recipe 7:")), None)
    assert recipe7_heading is not None, "docs/agent-setup.md is missing Recipe 7 (Lane 4)."
    py_blocks = fenced(recipes[recipe7_heading], "python")
    sh_blocks = fenced(recipes[recipe7_heading], "sh")
    assert len(py_blocks) == 1 and len(sh_blocks) == 1
    lane4_dir = tmp_path / "recipe-7-lane4"
    lane4_dir.mkdir()
    (lane4_dir / "test_checkout.py").write_text(py_blocks[0], encoding="utf-8")
    lane4_out = run_guide_block(lane4_dir, sh_blocks[0])
    assert "VERDICT: PASS" in lane4_out
    lane4_recordings = recordings_under(lane4_dir)
    assert len(lane4_recordings) == 1 and lane4_recordings[0].name == "evidattice.sqlite"
    with closing(sqlite3.connect(lane4_recordings[0].as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("SELECT close_state FROM runs").fetchall() == [("clean",)]
        kinds = {row[0] for row in db.execute("SELECT DISTINCT kind FROM events")}
        assert {"host.operation", "host.measurement", "host.check"} <= kinds

    # Headless CI shell block preserves gate's exit code even when explain --last fails on a 0-turn recording.
    ci_heading = next((title for title in recipes if title.startswith("Headless CI")), None)
    assert ci_heading is not None, "docs/agent-setup.md is missing Headless CI section."
    ci_block, = fenced(recipes[ci_heading], "sh")
    ci_dir = tmp_path / "headless-ci-zero-turn"
    (ci_dir / "recordings").mkdir(parents=True)
    empty_proxy = evidattice.Recorder(
        ci_dir / "recordings" / "evidattice.sqlite",
        capture="content",
        coverage={"producers": {"model": None, "host": None, "mcp": "proxy"}},
    )
    assert empty_proxy.close().portable
    run_guide_block(ci_dir, ci_block, expected_exit=2)
    assert json.loads((ci_dir / "gate.json").read_text(encoding="utf-8"))["data"]["status"] == "fail"


def test_agent_setup_recipe2_streaming_executes_live(tmp_path, monkeypatch):
    """Recipe 2 in docs/agent-setup.md runs live against offline AsyncOpenAI SSE + MCP peers."""
    import asyncio

    httpx2 = pytest.importorskip("httpx2")
    mcp = pytest.importorskip("mcp")
    mcp_types = pytest.importorskip("mcp_types")
    openai = pytest.importorskip("openai")
    from mcp.server import Server

    text = AGENT_SETUP.read_text(encoding="utf-8")
    parts = re.split(r"^### ([^\n]+)\n", text, flags=re.M)
    recipes = dict(zip(parts[1::2], parts[2::2]))
    recipe2_heading = next((title for title in recipes if title.startswith("Recipe 2:")), None)
    assert recipe2_heading is not None, "docs/agent-setup.md is missing Recipe 2."
    source, = fenced(recipes[recipe2_heading], "python")
    assert "async with await call.create() as stream:" in source
    assert "if call.tool_calls:" in source

    namespace: dict[str, object] = {}
    exec(compile(source, str(AGENT_SETUP), "exec"), namespace)
    run_streaming_turn = namespace["run_streaming_turn"]
    assert callable(run_streaming_turn)

    class _SSEFrames(httpx2.AsyncByteStream):
        def __init__(self, chunks):
            self._frames = [
                ("data: " + json.dumps(chunk) + "\n\n").encode("utf-8") for chunk in chunks
            ] + [b"data: [DONE]\n\n"]
            self.closed = False

        async def __aiter__(self):
            for frame in self._frames:
                yield frame

        async def aclose(self):
            self.closed = True

    monkeypatch.chdir(tmp_path)

    async def exercise():
        tool_requests = []
        mcp_calls = []

        async def on_list_tools(context, params):
            return mcp_types.ListToolsResult(tools=[mcp_types.Tool(
                name="echo",
                description="Echo text",
                input_schema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
            )])

        async def on_call_tool(context, params):
            mcp_calls.append({"name": params.name, "arguments": dict(params.arguments or {})})
            return mcp_types.CallToolResult(
                content=[mcp_types.TextContent(type="text", text="42")],
                is_error=False,
            )

        tool_chunks = [
            {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "chosen-model",
             "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
                 {"index": 0, "id": "call_echo", "type": "function",
                  "function": {"name": "echo", "arguments": '{"text":'}}
             ]}, "finish_reason": None}]},
            {"id": "c2", "object": "chat.completion.chunk", "created": 0, "model": "chosen-model",
             "choices": [{"index": 0, "delta": {"tool_calls": [
                 {"index": 0, "function": {"arguments": ' "hi"}'}}
             ]}, "finish_reason": None}]},
            {"id": "c3", "object": "chat.completion.chunk", "created": 0, "model": "chosen-model",
             "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        ]
        final_completion = {
            "id": "final-1", "object": "chat.completion", "created": 0, "model": "chosen-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Done: 42"},
                         "finish_reason": "stop"}],
        }
        tool_stream = _SSEFrames(tool_chunks)

        async def tool_provider(request):
            tool_requests.append(json.loads(request.content))
            if len(tool_requests) == 1:
                return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=tool_stream)
            return httpx2.Response(200, json=final_completion)

        tool_defs = [{"type": "function", "function": {
            "name": "echo", "parameters": {"type": "object", "properties": {"text": {"type": "string"}}},
        }}]
        server = Server("recipe2-live", on_list_tools=on_list_tools, on_call_tool=on_call_tool)
        async with openai.AsyncOpenAI(
            api_key="fixture-only", base_url="https://recipe2.invalid/v1", max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(tool_provider), trust_env=False),
        ) as client:
            async with mcp.Client(server) as native_mcp:
                result = await run_streaming_turn(
                    client, native_mcp,
                    [{"role": "user", "content": "Run echo"}],
                    tool_defs,
                )

        assert tool_stream.closed
        assert result.choices[0].message.content == "Done: 42"
        assert mcp_calls == [{"name": "echo", "arguments": {"text": "hi"}}]
        assert len(tool_requests) == 2
        assert tool_requests[1]["messages"] == [
            {"role": "user", "content": "Run echo"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_echo", "type": "function",
                 "function": {"name": "echo", "arguments": '{"text": "hi"}'}}
            ]},
            {"role": "tool", "tool_call_id": "call_echo", "content": "42"},
        ]

        # Direct 0-tool-call streaming Q&A turn also passes assert_evidence(rec).
        qa_requests = []
        qa_chunks = [
            {"id": "q1", "object": "chat.completion.chunk", "created": 0, "model": "chosen-model",
             "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hello "},
                          "finish_reason": None}]},
            {"id": "q2", "object": "chat.completion.chunk", "created": 0, "model": "chosen-model",
             "choices": [{"index": 0, "delta": {"content": "world"}, "finish_reason": "stop"}]},
        ]
        qa_stream = _SSEFrames(qa_chunks)

        async def qa_provider(request):
            qa_requests.append(json.loads(request.content))
            return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=qa_stream)

        async with openai.AsyncOpenAI(
            api_key="fixture-only", base_url="https://recipe2.invalid/v1", max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(qa_provider), trust_env=False),
        ) as qa_client:
            async with mcp.Client(server) as native_mcp:
                qa_result = await run_streaming_turn(
                    qa_client, native_mcp,
                    [{"role": "user", "content": "Say hello"}],
                    tool_defs,
                )

        assert qa_stream.closed
        assert qa_result == "Hello world"
        assert len(qa_requests) == 1
        assert len(mcp_calls) == 1

    asyncio.run(asyncio.wait_for(exercise(), timeout=15))

    recording = tmp_path / "recordings" / "evidattice.sqlite"
    assert recording.is_file()
    assert not any(Path(str(recording) + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("PRAGMA application_id").fetchone() == (0,)
        assert db.execute("PRAGMA user_version").fetchone() == (6,)
        assert db.execute("SELECT close_state FROM runs").fetchall() == [("clean",), ("clean",)]
