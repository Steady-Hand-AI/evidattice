"""What an agent host receives from the MCP inspection server.

The tests speak newline-delimited JSON-RPC to the installed server over
stdio, so they assert the wire content a host sees rather than one client
library's view of it. The server itself needs the optional MCP SDK.
"""
from contextlib import closing
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading

import pytest
from pytest_check import check

import evidattice

from .test_agent_guide import fenced, guide_linked_section

DEFAULT_TOOLS = {"gate", "summarize_problems", "list_runs", "find_turns", "explain_turn", "trace_back"}
# An identifier argument must say which tool's result supplies it.
ID_SOURCES = {
    "run_id": ("list_runs",),
    "turn_id": ("find_turns",),
    "model_call_id": ("explain_turn",),
    "request_event_id": ("explain_turn",),
    "artifact_id": ("explain_turn", "trace_back"),
}
PATH_SENTINEL = "PATH_SENTINEL_3b7e"
KEY_SENTINEL = "zz_unknown_key_sentinel_81aa"
VALUE_SENTINEL = "VALUE_SENTINEL_c40d"


class Session:
    """One stdio server process with sequential JSON-RPC requests."""

    def __init__(self, arguments, cwd, *, command=None, env=None):
        launcher = [command] if command is not None else [sys.executable, "-I", "-B", "-m", "evidattice"]
        self.process = subprocess.Popen([*launcher, *arguments], cwd=cwd, env=env,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, encoding="utf-8")
        self.watchdog = threading.Timer(30, self.process.kill)
        self.watchdog.start()
        self.next_id = 0

    def request(self, method, params=None):
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}}
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()
        while True:
            line = self.process.stdout.readline()
            assert line, "The server closed its output before answering " + method
            reply = json.loads(line)
            if reply.get("id") == self.next_id:
                return reply

    def notify(self, method):
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.process.stdin.flush()

    def initialize(self):
        reply = self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                            "clientInfo": {"name": "test", "version": "0"}})
        self.notify("notifications/initialized")
        return reply["result"]

    def close(self):
        try:
            self.process.stdin.close()
            self.process.wait(timeout=10)
        finally:
            self.watchdog.cancel()
            if self.process.poll() is None:
                self.process.kill()
            self.process.stdout.close()
            self.process.stderr.close()


@pytest.fixture(scope="module")
def recording(tmp_path_factory):
    parent = tmp_path_factory.mktemp("mcp-agent-metadata")
    origin = subprocess.run([sys.executable, "-I", "-B", "-c", "import evidattice; print(evidattice.__file__)"],
                            cwd=parent, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert origin.stdout.strip() == evidattice.__file__, "The server child must load the same installed package."
    made = subprocess.run([sys.executable, "-I", "-B", "-m", "evidattice.demo", "--output-dir", str(parent)],
                          cwd=parent, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert made.returncode == 0, made.stderr
    recording_path = parent / "evidattice-demo.sqlite"
    assert recording_path.is_file()
    return recording_path


@pytest.fixture
def session(recording, tmp_path):
    opened = []

    def open_session(*extra):
        current = Session(["mcp", str(recording), *extra], tmp_path)
        opened.append(current)
        return current

    yield open_session
    for current in opened:
        current.close()


def listed_tools(current):
    current.initialize()
    return current.request("tools/list")["result"]["tools"]


def undescribed(schema, prefix=""):
    """Property paths whose description is missing or too short to guide a caller."""
    missing = []
    for name, declared in schema.get("properties", {}).items():
        text = declared.get("description")
        if not isinstance(text, str) or len(text.strip()) < 12:
            missing.append(prefix + name)
        if isinstance(declared.get("properties"), dict):
            missing.extend(undescribed(declared, prefix + name + "."))
    return missing


def tool_text(reply):
    result = reply["result"]
    assert len(result["content"]) == 1 and result["content"][0]["type"] == "text"
    return result, json.loads(result["content"][0]["text"])


def startup(path, cwd):
    return subprocess.run([sys.executable, "-I", "-B", "-m", "evidattice", "mcp", str(path)], cwd=cwd,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)


def test_every_input_property_is_described_and_identifiers_name_their_source(session):
    """A caller can tell what each argument is and where an identifier comes from."""
    tools = listed_tools(session("--allow-content"))
    assert {tool["name"] for tool in tools} == DEFAULT_TOOLS | {"read_payload"}
    for tool in tools:
        schema = tool["inputSchema"]
        check.equal(undescribed(schema), [],
                    msg=f"{tool['name']}: every input property, including nested ones, has a description.")
        for name, sources in ID_SOURCES.items():
            if name in schema["properties"]:
                text = schema["properties"][name].get("description") or ""
                check.is_true(any(source in text for source in sources),
                              msg=f"{tool['name']}.{name} says which tool supplies it ({' or '.join(sources)}).")


def test_every_tool_is_titled_and_declared_read_only(session):
    """A host can show the tool and see that it does not modify anything."""
    for tool in listed_tools(session("--allow-content")):
        title = tool.get("title")
        check.is_true(isinstance(title, str) and bool(title.strip()), msg=f"{tool['name']} has a title.")
        annotations = tool.get("annotations") or {}
        check.is_true(annotations.get("readOnlyHint") is True, msg=f"{tool['name']} declares readOnlyHint true.")
        check.is_false(annotations.get("destructiveHint") is True, msg=f"{tool['name']} is not declared destructive.")


def test_server_instructions_give_the_call_order_and_the_verdict_limit(session):
    """The instructions tell an agent which tools exist and to start with the verdict."""
    instructions = session().initialize().get("instructions") or ""
    for tool in sorted(DEFAULT_TOOLS):
        check.is_true(tool in instructions, msg=f"The instructions name {tool}.")
    positions = [instructions.find(tool) for tool in ("gate", "find_turns", "explain_turn", "trace_back")]
    check.is_true(all(position >= 0 for position in positions) and positions == sorted(positions),
                  msg="The instructions present gate, find_turns, explain_turn, trace_back in call order.")
    check.is_true("verdict" in instructions, msg="The instructions say where the verdict comes from.")
    check.is_true("untrusted" in instructions, msg="The instructions keep the untrusted-content warning.")
    check.less_equal(len(instructions), 2000, msg="The instructions stay short.")


def test_argument_errors_name_the_problem_without_echoing_caller_text(session, recording):
    """A wrong call tells the agent which argument to fix."""
    current = session()
    current.initialize()
    runs = tool_text(current.request("tools/call", {"name": "list_runs", "arguments": {}}))[1]
    run_id = runs["data"]["items"][0]["run_id"]

    result, body = tool_text(current.request("tools/call", {"name": "explain_turn", "arguments": {"run_id": run_id}}))
    check.is_true(result.get("isError") is True, msg="A missing required argument is a tool error.")
    check.equal((body["error"]["code"], body["error"]["reason"]), ("invalid_request", "invalid_arguments"),
                msg="The error code and reason are unchanged.")
    check.is_true("turn_id" in body["error"]["message"], msg="The message names the missing argument turn_id.")

    reply = current.request("tools/call", {"name": "list_runs", "arguments": {KEY_SENTINEL: VALUE_SENTINEL}})
    rendered = json.dumps(reply)
    result, body = tool_text(reply)
    check.is_true(result.get("isError") is True, msg="An unknown argument is a tool error.")
    check.is_true("limit" in body["error"]["message"] and "cursor" in body["error"]["message"],
                  msg="The message lists the arguments list_runs accepts.")
    check.is_false(KEY_SENTINEL in rendered or VALUE_SENTINEL in rendered,
                   msg="Caller-supplied argument names and values are not echoed.")


def test_wire_shape_stays_bounded_and_unduplicated(session):
    """The default tools, one JSON text block, no structured copy."""
    current = session()
    tools = listed_tools(current)
    check.equal({tool["name"] for tool in tools}, DEFAULT_TOOLS, msg="The default server lists exactly these tools.")
    for tool in tools:
        check.is_false(tool["inputSchema"]["additionalProperties"], msg="No undeclared argument is accepted.")
    result, body = tool_text(current.request("tools/call", {"name": "list_runs", "arguments": {}}))
    check.is_true(result.get("structuredContent") is None, msg="The result is not duplicated as structured content.")
    check.is_true(body["ok"] is True and body["untrusted_content"] is True, msg="The envelope is unchanged.")


def test_guide_tool_list_and_inspector_entry_match_the_server(session, recording, tmp_path):
    """The linked procedure names the server's tools and its inspector entry starts."""
    procedure = guide_linked_section("mcp-inspection.md", "investigate-over-mcp")
    documented = re.findall(r"^\d+\. `([a-z_]+)`", procedure, re.M)
    served = {tool["name"] for tool in listed_tools(session("--allow-content"))}
    check.equal(set(documented), served, msg="The linked MCP steps name exactly the tools the server lists.")
    check.equal(documented[:4], ["gate", "find_turns", "explain_turn", "trace_back"],
                msg="The linked procedure starts with the verdict and follows its witnesses.")

    config = guide_linked_section("mcp-inspection.md", "configure-a-host")
    block = next(json.loads(body) for body in fenced(config, "json") if "mcpServers" in body)
    inspector, = block["mcpServers"].values()
    command = Path(inspector["command"])
    action, filename = inspector["args"]
    assert command.is_absolute() and command.name == "evidattice"
    assert action == "mcp" and Path(filename).is_absolute() and Path(filename).name == "evidattice-demo.sqlite"
    setup = "\n".join(fenced(config, "sh")).splitlines()
    assert "command -v evidattice" in setup and "evidattice demo" in setup

    # Resolve the two placeholders as documented, then start the host without the activated PATH.
    bindir = Path(sys.executable).parent
    resolved = subprocess.check_output(["/bin/sh", "-c", "command -v evidattice"], cwd=tmp_path,
                                       env={"PATH": str(bindir)}, text=True).strip()
    assert Path(resolved) == bindir / command.name
    faithful = recording.with_name(Path(filename).name)
    current = Session([action, str(faithful)], tmp_path, command=resolved, env={"PATH": str(tmp_path)})
    try:
        info = current.initialize()["serverInfo"]
        check.equal(info["name"], "evidattice-inspection", msg="The documented inspector entry completes initialize.")
        _, verdict = tool_text(current.request("tools/call", {"name": "gate", "arguments": {}}))
        assert verdict["ok"] is True and verdict["data"]["status"] == "pass"
    finally:
        current.close()


def test_startup_refusals_are_distinct_and_actionable(recording, tmp_path):
    """A host operator can tell why the server did not start."""
    missing = tmp_path / f"{PATH_SENTINEL}-missing.sqlite"
    directory = tmp_path / f"{PATH_SENTINEL}-directory"
    directory.mkdir()
    not_sqlite = tmp_path / f"{PATH_SENTINEL}-text.sqlite"
    not_sqlite.write_text("this is not a database\n" * 20, encoding="utf-8")
    symlink = tmp_path / f"{PATH_SENTINEL}-symlink.sqlite"
    symlink.symlink_to(recording)
    wrong_version = tmp_path / f"{PATH_SENTINEL}-wrong-version.sqlite"
    wrong_version.write_bytes(recording.read_bytes())
    with closing(sqlite3.connect(wrong_version)) as connection:
        connection.execute("PRAGMA user_version = 7")

    outcomes = {name: startup(path, tmp_path) for name, path in (
        ("missing", missing), ("directory", directory), ("not_sqlite", not_sqlite),
        ("symlink", symlink), ("wrong_version", wrong_version),
    )}
    for name, outcome in outcomes.items():
        check.equal(outcome.returncode, 3, msg=f"{name}: the refusal keeps exit code 3.")
        check.equal(outcome.stdout, "", msg=f"{name}: nothing is written to protocol stdout.")
        check.is_false(PATH_SENTINEL in outcome.stderr, msg=f"{name}: the path is not echoed.")
    messages = {name: outcome.stderr.strip().lower() for name, outcome in outcomes.items()}
    check.equal(len(set(messages.values())), 5, msg="The startup refusals have five different messages.")
    check.is_true("not found" in messages["missing"] or "does not exist" in messages["missing"],
                  msg="A missing file is reported as missing.")
    check.is_true("directory" in messages["directory"], msg="A directory is reported as a directory.")
    check.is_true("sqlite" in messages["not_sqlite"] and "not a" in messages["not_sqlite"],
                  msg="A non-database file is reported as not a SQLite recording.")
    check.is_true("symbolic link" in messages["symlink"],
                  msg="A symbolic link is refused with a distinct message.")
    check.is_true("schema version 6" in messages["wrong_version"],
                  msg="A wrong schema version reports that database schema version 6 is required.")


@pytest.mark.parametrize("application_id", [0x51525354, 0x46524248], ids=["foreign", "retired-schema7"])
def test_startup_refuses_foreign_application_id(recording, tmp_path, application_id):
    foreign = tmp_path / f"{PATH_SENTINEL}-foreign.sqlite"
    foreign.write_bytes(recording.read_bytes())
    with closing(sqlite3.connect(foreign)) as connection:
        connection.execute(f"PRAGMA application_id = {application_id}")
        if application_id == 0x46524248:
            connection.execute("PRAGMA user_version = 7")
    before = foreign.read_bytes()
    outcome = startup(foreign, tmp_path)
    assert outcome.returncode == 3 and outcome.stdout == ""
    assert "application id" in outcome.stderr.lower() and PATH_SENTINEL not in outcome.stderr
    assert foreign.read_bytes() == before


def test_gate_tool_gives_the_verdict_and_run_id_is_optional(session):
    """An agent gets the verdict in one call and need not look up the run of a one-run recording."""
    current = session()
    assert [tool["name"] for tool in listed_tools(current)][0] == "gate"
    _, verdict = tool_text(current.request("tools/call", {"name": "gate", "arguments": {}}))
    assert verdict["ok"] and verdict["operation"] == "gate"
    assert verdict["data"]["status"] in ("pass", "fail", "unknown")
    assert verdict["data"]["expectations"]["min_activity"] == {"answer_occurrences": 1}
    _, turns = tool_text(current.request("tools/call", {"name": "find_turns", "arguments": {}}))
    assert turns["ok"] and turns["data"]["items"]
    turn_id = turns["data"]["items"][0]["turn"]["turn_id"]
    _, explained = tool_text(current.request("tools/call", {"name": "explain_turn", "arguments": {"turn_id": turn_id}}))
    assert explained["ok"] and explained["scope"]["turn_id"] == turn_id


@pytest.mark.parametrize("population", [0, 2], ids=["zero-runs", "two-runs"])
def test_zero_and_multi_run_default_selection(recording, tmp_path, population):
    path = tmp_path / "runs.sqlite"
    shutil.copyfile(recording, path)
    first_run = None
    with closing(sqlite3.connect(path)) as connection:
        if population == 0:
            for table in ("links", "operations", "findings", "events", "turns", "artifacts", "runs"):
                connection.execute(f"DELETE FROM {table}")
        else:
            connection.row_factory = sqlite3.Row
            row = dict(connection.execute("SELECT * FROM runs ORDER BY started_at, run_id LIMIT 1").fetchone())
            first_run = row["run_id"]
            row["run_id"] = "second-run"
            row["started_at"] = "9999-01-01T00:00:00Z"
            connection.execute("INSERT INTO runs (" + ",".join(row) + ") VALUES (" + ",".join("?" * len(row)) + ")", list(row.values()))
        connection.commit()
    before = path.read_bytes()
    current = Session(["mcp", str(path), "--allow-content"], tmp_path)
    try:
        current.initialize()
        if population == 0:
            for name, arguments in (("gate", {}), ("find_turns", {}), ("explain_turn", {"turn_id": "t_any"}),
                                    ("trace_back", {"request_event_id": "e_any"}), ("read_payload", {"artifact_id": "a_any"})):
                _, envelope = tool_text(current.request("tools/call", {"name": name, "arguments": arguments}))
                check.equal((envelope["ok"], envelope.get("error", {}).get("reason")), (False, "no_runs"), msg=name)
        else:
            for name in ("gate", "find_turns"):
                _, envelope = tool_text(current.request("tools/call", {"name": name, "arguments": {}}))
                check.equal((envelope["ok"], envelope["scope"].get("run_id")), (True, "second-run"), msg=name)
            for name, arguments, expected_reason in (
                ("explain_turn", {"turn_id": "t_any"}, "unknown_turn"),
                ("trace_back", {"request_event_id": "e_any"}, "unknown_event"),
                ("read_payload", {"artifact_id": "a_any"}, "unknown_artifact"),
            ):
                _, envelope = tool_text(current.request("tools/call", {"name": name, "arguments": arguments}))
                check.equal((envelope["ok"], envelope.get("error", {}).get("reason")), (False, expected_reason), msg=name)
            _, historical = tool_text(current.request("tools/call", {"name": "find_turns", "arguments": {"run_id": first_run}}))
            check.equal((historical["ok"], historical["scope"].get("run_id")), (True, first_run), msg="explicit run_id")
    finally:
        current.close()
    assert path.read_bytes() == before

