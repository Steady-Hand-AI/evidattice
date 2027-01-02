"""Real SDK clients launch the installed inspector over subprocess stdio.

Database mutations below are explicit reader-input controls. Successful inputs
come from the existing genuine SDK producer or the public Recorder/snapshot API.
"""
from contextlib import asynccontextmanager, closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.shared.exceptions import MCPError
import pytest
from pytest_check import check

from evidattice import Recorder, inspect
from evidattice._mcp_inspect import _Recording

from .recordings import integration_recording


URI = "mfr://schema/inspection"
TOOLS = {"gate", "summarize_problems", "list_runs", "find_turns", "explain_turn", "trace_back"}
CLI = str(Path(sys.executable).with_name("evidattice"))
SUFFIXES = ("", "-wal", "-shm", "-journal")
SECRET = "retained-only secret 🌱 café "
COVERAGE = {"producers": {"model": "fixture.model", "host": "fixture.host", "mcp": None},
            "model_complete": True}


def inventory(path):
    return {suffix: hashlib.sha256(Path(str(path) + suffix).read_bytes()).hexdigest()
            for suffix in SUFFIXES if Path(str(path) + suffix).is_file()}


@pytest.fixture
def recording(tmp_path):
    original, symbols = integration_recording()
    path = tmp_path / "selected recording ? #.sqlite"
    shutil.copyfile(original, path)
    return path, symbols


@asynccontextmanager
async def client(path, tmp_path, *, allow_content=False):
    outside = tmp_path / "outside-checkout"
    outside.mkdir(exist_ok=True)
    args = ["mcp", str(path), *(["--allow-content"] if allow_content else [])]
    async with Client(StdioServerParameters(command=CLI, args=args, cwd=outside),
                      read_timeout_seconds=10) as native:
        yield native


async def call(native, name, arguments=None, *, ok=True):
    result = await native.call_tool(name, arguments or {})
    assert len(result.content) == 1, "The transport returns one inspection JSON block, not duplicate result bodies."
    assert result.content[0].type == "text", "Inspection results use one compact JSON text block."
    check.is_none(result.structured_content, msg="Structured content must not duplicate the bounded inspection result.")
    text = result.content[0].text
    value = json.loads(text)
    check.equal(text, json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")),
                msg="The exact tool text uses the existing compact UTF-8 JSON encoding.")
    check.equal(result.is_error, not ok, msg="The SDK tool error flag agrees with inspection success/refusal.")
    check.equal(value["ok"], ok, msg="A protocol success must not disguise an inspection failure.")
    budget = (arguments or {}).get("max_output_bytes", 65536)
    if type(budget) is int and 1024 <= budget <= 1048576:
        check.less_equal(len(text.encode()), budget, msg="The encoded JSON text fits the requested budget, excluding MCP framing.")
    if not ok:
        check.less_equal(len(text.encode()), 1024, msg="Errors have a small independent encoded bound.")
        check.is_not_in("Traceback", text, msg="Tool failures do not expose Python tracebacks.")
    return value


def test_installed_stdio_discovery_and_reader_equivalent_navigation(recording, tmp_path, run_sdk_async):
    path, s = recording
    before = inventory(path)
    probe = subprocess.run([sys.executable, "-I", "-B", "-c",
                            "import evidattice; print(evidattice.__file__)"],
                           cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert probe.returncode == 0 and "site-packages" in probe.stdout, "The genuine evidattice child must use the installed distribution outside the checkout."

    async def scenario():
        async with client(path, tmp_path) as native:
            assert native.server_info is not None
            assert native.server_info.name == "evidattice-inspection"
            assert native.server_info.version == "0.6.0"
            declarations = await native.list_tools()
            check.equal({tool.name for tool in declarations.tools}, TOOLS,
                        msg="The default server exposes exactly six bounded read-only tools.")
            check.equal(len(declarations.tools), 6, msg="Discovery has no duplicate tools.")
            for tool in declarations.tools:
                schema = tool.input_schema
                check.is_false(schema["additionalProperties"], msg="No undeclared path, SQL or command argument is accepted.")
                check.equal(schema["properties"]["timeout"]["maximum"], 30, msg="Every reader advertises the shared deadline ceiling.")
                check.equal(schema["properties"]["max_output_bytes"]["maximum"], 1048576,
                            msg="Every reader advertises the shared encoded JSON ceiling.")
            resources = await native.list_resources()
            check.equal([str(resource.uri) for resource in resources.resources], [URI],
                        msg="The only resource is the fixed installed inspection schema.")
            resource = await native.read_resource(URI)
            assert len(resource.contents) == 1
            check.equal(json.loads(resource.contents[0].text), inspect.schema(),
                        msg="The resource is the existing inspection contract, not a competing schema.")
            check.less_equal(len(resource.contents[0].text.encode()), 65536, msg="The static resource has a fixed encoded-response bound.")
            with pytest.raises(MCPError) as unavailable:
                await native.read_resource("file:///PRIVATE-RESOURCE-SENTINEL")
            check.is_not_in("PRIVATE-", str(unavailable.value), msg="Unknown resource errors never echo a client-supplied location.")
            cases = [
                ("summarize_problems", {"run_id": s["R"]}, inspect.diagnose(path, s["R"], no_content=True)),
                ("list_runs", {}, inspect.runs(path, no_content=True)),
                ("find_turns", {"run_id": s["R"], "filters": {"text_mismatch": True}},
                 inspect.find_turns(path, s["R"], filters={"text_mismatch": True}, no_content=True)),
                ("explain_turn", {"run_id": s["R"], "turn_id": s["T1"], "model_call_id": s["M1"]},
                 inspect.explain(path, s["R"], s["T1"], s["M1"], no_content=True)),
                ("trace_back", {"run_id": s["R"], "request_event_id": s["W1"]},
                 inspect.slice(path, s["R"], s["W1"], no_content=True)),
            ]
            for name, arguments, expected in cases:
                actual = await call(native, name, arguments)
                check.equal(actual, expected, msg=f"{name} preserves the existing reader's facts, unknowns and cutoffs.")
            turns = cases[2][2]["data"]["items"]
            check.equal([item["turn"]["turn_id"] for item in turns], [s["T1"], s["T2"]],
                        msg="The genuine fixture exposes both the initial rewrite and its later retained occurrence.")
    run_sdk_async(scenario())
    check.equal(inventory(path), before, msg="All discovery and navigation leave the portable source bytes and fileset unchanged.")


def test_pagination_cutoffs_and_session_recovery(recording, tmp_path, run_sdk_async):
    path, s = recording

    async def scenario():
        async with client(path, tmp_path) as native:
            first = await call(native, "find_turns", {"run_id": s["R"], "limit": 1})
            assert first["data"]["has_more"] and first["data"]["next_cursor"]
            second = await call(native, "find_turns", {"run_id": s["R"], "limit": 1,
                                                        "cursor": first["data"]["next_cursor"]})
            check.equal([first["data"]["items"][0]["turn"]["turn_id"], second["data"]["items"][0]["turn"]["turn_id"]],
                        [s["T1"], s["T2"]], msg="The reader cursor resumes the exact fixed recording without repeats.")
            check.is_false(second["data"]["has_more"], msg="The second page exhausts the fixture.")
            bounded = await call(native, "trace_back", {"run_id": s["R"], "request_event_id": s["W1"], "limit": 1, "max_depth": 0})
            check.is_true(bool(bounded["cutoffs"]), msg="A small ancestry traversal preserves its explicit incomplete cutoff.")
            timed = await call(native, "list_runs", {"timeout": 1e-100}, ok=False)
            check.equal(timed["error"]["code"], "query_timeout", msg="A real reader deadline becomes a normal tool error.")
            recovered = await call(native, "list_runs")
            check.equal(recovered["data"]["items"][0]["run_id"], s["R"], msg="The same session remains usable after a timed-out read.")
    run_sdk_async(scenario())


@pytest.mark.parametrize("name,arguments", [
    ("list_runs", {"path": "PRIVATE-PATH-SENTINEL"}),
    ("list_runs", {"limit": True}),
    ("list_runs", {"limit": 201}),
    ("list_runs", {"timeout": 31}),
    ("list_runs", {"max_output_bytes": 1023}),
    ("list_runs", {"max_output_bytes": 1048577}),
    ("list_runs", {"cursor": "PRIVATE-CURSOR-SENTINEL"}),
    ("find_turns", {"run_id": "PRIVATE-UNKNOWN-RUN"}),
    ("find_turns", {"run_id": "R", "filters": {"sql": "PRIVATE-SQL-SENTINEL"}}),
    ("explain_turn", {"run_id": "R", "turn_id": "PRIVATE-UNKNOWN-TURN"}),
    ("explain_turn", {"run_id": "R", "turn_id": "T1", "model_call_id": "PRIVATE-UNKNOWN-MODEL"}),
    ("trace_back", {"run_id": "R", "request_event_id": "PRIVATE-UNKNOWN-EVENT"}),
])
def test_invalid_requests_are_safe_and_recoverable(recording, tmp_path, run_sdk_async, name, arguments):
    path, s = recording
    arguments = {key: s[value] if type(value) is str and value in {"R", "T1"} else value
                 for key, value in arguments.items()}

    async def scenario():
        async with client(path, tmp_path) as native:
            value = await call(native, name, arguments, ok=False)
            check.is_not_in("PRIVATE-", json.dumps(value), msg="Rejected client values are not echoed in bounded error text.")
            await call(native, "list_runs")
    run_sdk_async(scenario())


def test_multi_run_defaults_to_latest_and_allows_explicit_selection(recording, tmp_path, run_sdk_async):
    path, s = recording
    with closing(sqlite3.connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        row = dict(connection.execute("SELECT * FROM runs LIMIT 1").fetchone())
        row["run_id"] = "second-recorded-run"
        row["started_at"] = "9999-01-01T00:00:00Z"
        connection.execute("INSERT INTO runs (" + ",".join(row) + ") VALUES (" + ",".join("?" for _ in row) + ")", list(row.values()))
        connection.commit()

    async def scenario():
        async with client(path, tmp_path) as native:
            latest_diag = await call(native, "summarize_problems")
            check.equal(latest_diag["scope"]["run_id"], "second-recorded-run",
                        msg="Omitting run_id defaults to the latest recorded run.")
            latest_turns = await call(native, "find_turns")
            check.equal(latest_turns["scope"]["run_id"], "second-recorded-run",
                        msg="find_turns defaults to the latest recorded run.")
            historical = await call(native, "summarize_problems", {"run_id": s["R"]})
            check.equal(historical["scope"]["run_id"], s["R"], msg="Explicit run_id selects an earlier run.")
            page = await call(native, "list_runs", {"limit": 1})
            assert page["data"]["has_more"]
            last = await call(native, "list_runs", {"limit": 1, "cursor": page["data"]["next_cursor"]})
            check.is_false(last["data"]["has_more"], msg="Run pagination also uses the reader's exact continuation.")
    run_sdk_async(scenario())


@pytest.fixture
def content_recording(tmp_path):
    path = tmp_path / "content.sqlite"
    recorder = Recorder(path, capture="content", coverage=COVERAGE)
    try:
        with recorder.turn("ordinary turn label") as turn:
            receipt = recorder.observe("model.request", scope=recorder.capture_scope(),
                                       payload={"messages": [{"role": "user", "content": SECRET * 200}]},
                                       facts={"message_path": "/messages", "messages": [
                                           {"bindings": [], "unresolved": [], "complete": True}]})
            assert receipt.status == "accepted"
            terminal = recorder.observe("model.response", scope=recorder.capture_scope(), payload={"answer": "done"},
                                        facts={"model_call_id": receipt.model_call_id, "state": "complete"})
            assert terminal.status == "accepted"
        run_id, turn_id = recorder.capture_scope().run_id, turn.receipt.turn_id
    finally:
        assert recorder.close().portable
    with closing(sqlite3.connect(path)) as connection:
        artifact_id, body = connection.execute("SELECT artifact_id,body_text FROM artifacts WHERE body_text LIKE ?", ("%retained-only%",)).fetchone()
    return path, run_id, turn_id, artifact_id, body


@pytest.mark.parametrize("allow_content", [False, True], ids=["default", "opt-in"])
def test_content_is_explicit_and_utf8_windowed(content_recording, tmp_path, run_sdk_async, allow_content):
    path, run_id, turn_id, artifact_id, body = content_recording

    async def scenario():
        async with client(path, tmp_path, allow_content=allow_content) as native:
            tools = await native.list_tools()
            check.equal({tool.name for tool in tools.tools}, TOOLS | ({"read_payload"} if allow_content else set()),
                        msg="Only startup opt-in changes payload-tool availability.")
            for name, args in [("list_runs", {}), ("summarize_problems", {"run_id": run_id}),
                               ("find_turns", {"run_id": run_id}), ("explain_turn", {"run_id": run_id, "turn_id": turn_id})]:
                ordinary = await call(native, name, args)
                check.is_not_in(SECRET, json.dumps(ordinary, ensure_ascii=False),
                                msg="Ordinary tools omit retained bodies even when explicit payload access is enabled.")
            if not allow_content:
                # The current SDK rejects unavailable modern tools during schema
                # negotiation. Either a protocol refusal or a tool refusal is valid;
                # neither may disclose the requested payload.
                try:
                    denied = await call(native, "read_payload", {"run_id": run_id, "artifact_id": artifact_id}, ok=False)
                    check.is_not_in(SECRET, json.dumps(denied, ensure_ascii=False), msg="An undiscovered tool cannot bypass content policy.")
                except MCPError as error:
                    check.is_not_in(SECRET, str(error), msg="SDK unavailable-tool rejection contains no retained body.")
                await call(native, "list_runs")
                return
            raw = body.encode()
            offset = raw.index("🌱".encode())
            arguments = {"run_id": run_id, "artifact_id": artifact_id, "offset": offset, "max_bytes": 7}
            window = await call(native, "read_payload", arguments)
            check.equal(window["data"]["text"].encode(), raw[offset:offset + 7], msg="The payload window preserves exact independently retained UTF-8 bytes.")
            check.equal(window["data"]["next_offset"], offset + 7, msg="Payload continuation is an absolute byte offset.")
            await call(native, "read_payload", {**arguments, "offset": offset + 1}, ok=False)
            await call(native, "read_payload", {**arguments, "artifact_id": "unavailable"}, ok=False)
            capped = await call(native, "read_payload", {**arguments, "offset": 0, "max_bytes": 65536, "max_output_bytes": 1024})
            check.is_true(bool(capped["cutoffs"]), msg="A byte-limited payload reports its explicit output cutoff.")
            check.equal(capped["data"]["text"].encode(), raw[:capped["data"]["returned_bytes"]], msg="Budget shrinking retains a correct UTF-8 prefix, not silently altered content.")
    run_sdk_async(scenario())


@pytest.mark.parametrize("state", ["symlink", "wal-symlink", "unsupported-format", "invalid"])
def test_startup_refuses_filesets_before_sqlite_can_touch_them(recording, tmp_path, state):
    path, _ = recording
    target = path
    if state == "symlink":
        target = tmp_path / "PRIVATE-SYMLINK.sqlite"
        target.symlink_to(path)
    elif state == "wal-symlink":
        wal_target = tmp_path / "PRIVATE-WAL-TARGET"
        wal_target.write_bytes(b"PRIVATE-WAL-SENTINEL")
        Path(str(path) + "-wal").symlink_to(wal_target)
    elif state == "unsupported-format":
        body = bytearray(path.read_bytes())
        body[18:20] = b"\x03\x03"
        path.write_bytes(body)
    else:
        path.write_bytes(b"PRIVATE-INVALID-DATABASE-BYTES")
    before = inventory(path)
    child = subprocess.run([CLI, "mcp", str(target)], cwd=tmp_path, input="", capture_output=True, text=True, timeout=10)
    check.equal(child.returncode, 3, msg="Unsafe or unsupported startup input has the storage-class refusal exit.")
    check.equal(child.stdout, "", msg="Startup refusal never writes prose to MCP stdout.")
    check.is_not_in("Traceback", child.stderr, msg="Startup storage failure is safe and concise.")
    check.is_not_in("PRIVATE-", child.stderr, msg="Storage refusal never prints input bytes or paths.")
    check.equal(inventory(path), before, msg="Refusal neither opens SQLite nor alters existing files.")


def test_live_wal_and_same_inode_append_succeed_in_active_mcp_session(tmp_path, run_sdk_async):
    path = tmp_path / "live-append.sqlite"

    def record_turn(recorder, label):
        with recorder.turn(label) as turn:
            req = recorder.observe("model.request", scope=recorder.capture_scope(),
                                   payload={"messages": []}, facts={"messages": []})
            assert req.status == "accepted"
            resp = recorder.observe("model.response", scope=recorder.capture_scope(),
                                    payload={"answer": label}, facts={"model_call_id": req.model_call_id, "state": "complete"})
            assert resp.status == "accepted"
        return recorder.capture_scope().run_id, turn.receipt.turn_id

    def wait_committed(recorder):
        deadline, pause = time.monotonic() + 10, threading.Event()
        while recorder.health().ordinary.used_slots and time.monotonic() < deadline:
            pause.wait(.002)
        assert recorder.health().ordinary.used_slots == 0

    r1 = Recorder(path, capture="content", coverage=COVERAGE)
    try:
        run1, turn1 = record_turn(r1, "run-1")
    finally:
        assert r1.close().portable

    r2 = Recorder(path, capture="content", coverage=COVERAGE)
    try:
        run2, turn2 = record_turn(r2, "run-2")
        wait_committed(r2)
        with path.open("rb") as source:
            assert source.read(20)[18:20] == b"\x02\x02", "Open writer must be in live WAL mode."

        async def scenario():
            nonlocal r2
            async with client(path, tmp_path) as native:
                runs_live = await call(native, "list_runs")
                check.equal([item["run_id"] for item in runs_live["data"]["items"]], [run1, run2],
                            msg="Live WAL MCP session lists both closed run 1 and open run 2.")
                turns_live = await call(native, "find_turns")
                check.equal(turns_live["scope"]["run_id"], run2, msg="Live WAL MCP defaults to newest run 2.")
                check.equal(turns_live["data"]["items"][0]["turn"]["turn_id"], turn2)
                turns_hist = await call(native, "find_turns", {"run_id": run1})
                check.equal(turns_hist["data"]["items"][0]["turn"]["turn_id"], turn1)

                assert r2.close().portable
                r2 = None
                r3 = Recorder(path, capture="content", coverage=COVERAGE)
                try:
                    run3, turn3 = record_turn(r3, "run-3")
                finally:
                    assert r3.close().portable

                runs_after = await call(native, "list_runs")
                check.equal([item["run_id"] for item in runs_after["data"]["items"]], [run1, run2, run3],
                            msg="Same-inode append is immediately visible in the active MCP session.")
                turns_after = await call(native, "find_turns")
                check.equal(turns_after["scope"]["run_id"], run3, msg="Active MCP defaults to newly appended run 3.")
                check.equal(turns_after["data"]["items"][0]["turn"]["turn_id"], turn3)
                verdict = await call(native, "gate", {"expect": ["model", "host"], "min_activity": {"model_requests": 1}})
                check.equal((verdict["scope"]["run_id"], verdict["data"]["status"]), (run3, "pass"),
                            msg="Active MCP gate defaults to newly appended run 3 and evaluates cleanly.")
                still_run1 = await call(native, "find_turns", {"run_id": run1})
                check.equal(still_run1["data"]["items"][0]["turn"]["turn_id"], turn1)

        run_sdk_async(scenario())
    finally:
        if r2 is not None:
            assert r2.close().writer_stopped


def test_portable_snapshot_with_open_run_is_valid(tmp_path, run_sdk_async):
    source, output = tmp_path / "live.sqlite", tmp_path / "snapshot.sqlite"
    recorder = Recorder(source, capture="content", coverage=COVERAGE)
    try:
        with recorder.turn("recorded open run"):
            pass
        deadline, pause = time.monotonic() + 10, threading.Event()
        while recorder.health().ordinary.used_slots and time.monotonic() < deadline:
            pause.wait(.002)
        assert recorder.health().ordinary.used_slots == 0
        snapshot = inspect.snapshot(source, output)
        assert snapshot["ok"]
        before = inventory(output)

        async def scenario():
            async with client(output, tmp_path) as native:
                runs = await call(native, "list_runs")
                check.equal(runs["data"]["items"][0]["close_state"], "open",
                            msg="A portable file is accepted without pretending its recorded run is closed.")
        run_sdk_async(scenario())
        check.equal(inventory(output), before, msg="Reading the standalone snapshot leaves its fileset unchanged.")
    finally:
        assert recorder.close().writer_stopped


@pytest.mark.parametrize("change", ["unsupported-format", "wal-symlink", "replacement"])
def test_reader_owns_connections_and_refuses_changed_file(recording, monkeypatch, change):
    path, _ = recording
    fixed = _Recording(path, False)
    opened, closed = [], []
    original = sqlite3.connect

    class Tracked(sqlite3.Connection):
        def close(self):
            closed.append(id(self))
            super().close()

    def connect(*args, **kwargs):
        value = original(*args, **kwargs, factory=Tracked)
        opened.append(id(value))
        return value

    monkeypatch.setattr(sqlite3, "connect", connect)
    assert fixed.call("list_runs", {})["ok"]
    assert not fixed.call("list_runs", {"timeout": 1e-100})["ok"]
    assert fixed.call("list_runs", {})["ok"]
    check.equal(closed, opened, msg="Each successful or interrupted read closes its own connection before returning.")
    count = len(opened)
    if change == "wal-symlink":
        Path(str(path) + "-wal").symlink_to(path)
    elif change == "unsupported-format":
        data = bytearray(path.read_bytes())
        data[18:20] = b"\x03\x03"
        path.write_bytes(data)
    else:
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
    refused = fixed.call("list_runs", {})
    expected_code = "incompatible_schema" if change == "unsupported-format" else "recording_unreadable"
    check.equal(refused["error"]["code"], expected_code,
                msg="A replaced inode, symlink sidecar, or unsupported SQLite format is refused in the same session.")
    if change == "replacement":
        check.equal(refused["error"]["reason"], "recording_changed")
    check.equal(len(opened), count, msg="The file identity and header check runs before SQLite can touch the file.")


def test_clean_stdio_eof_exits_without_nonprotocol_output(recording, tmp_path):
    path, _ = recording
    before = inventory(path)
    child = subprocess.run([CLI, "mcp", str(path)], cwd=tmp_path, input="", capture_output=True, text=True, timeout=10)
    check.equal(child.returncode, 0, msg="Normal transport EOF reaps the owned server process.")
    check.equal(child.stdout, "", msg="The idle server produces no banner or other nonprotocol stdout.")
    check.equal(child.stderr, "", msg="Clean shutdown has no traceback or cleanup error.")
    check.equal(inventory(path), before, msg="Even startup/shutdown alone cannot create SQLite sidecars.")


def test_mcp_rejects_null_required_arguments_and_exposes_synced_metadata(recording):
    from evidattice._mcp_inspect import _FILTERS, _TOOLS

    path, _ = recording
    handle = _Recording(path, allow_content=True)
    for tool_name, field in (("explain_turn", "turn_id"), ("trace_back", "request_event_id"), ("read_payload", "artifact_id")):
        result = handle.call(tool_name, {field: None})
        assert result["ok"] is False and result["data"] is None, (tool_name, result)
        assert (result["error"]["code"], result["error"]["reason"]) == ("invalid_request", "invalid_arguments"), (tool_name, result)
        assert field in result["error"]["message"]

    outcome_desc = _FILTERS["properties"]["host_outcome"]["description"]
    for outcome in ("returned", "error", "cancelled", "passed", "failed", "skipped", "rerun"):
        assert outcome in outcome_desc, outcome
    gate_desc = _TOOLS["gate"][2]
    for term in ("model_responses", "decision_accountability", "run_open"):
        assert term in gate_desc, term
    assert "unanswered_decision" in _TOOLS["summarize_problems"][2]


def test_examples_inspect_recording_defaults_to_latest_on_multi_run_db(tmp_path, run_sdk_async):
    import runpy

    examples = Path(__file__).resolve().parents[1] / "examples"
    roundtrip_mod = runpy.run_path(str(examples / "tool_roundtrip.py"))
    inspect_mod = runpy.run_path(str(examples / "inspect_recording.py"))
    path = tmp_path / "multi-roundtrip.sqlite"

    s1 = run_sdk_async(roundtrip_mod["record_roundtrip"](path))
    s2 = run_sdk_async(roundtrip_mod["record_roundtrip"](path))
    run1, run2 = s1["capture"]["run_id"], s2["capture"]["run_id"]
    assert run1 != run2

    latest_report = run_sdk_async(inspect_mod["inspect_recording"](path, None, False), timeout=20)
    expected_keys = {"tools", "resources", "schema", "runs", "problems", "turns", "overview", "detail", "ancestry"}
    assert set(latest_report) == expected_keys
    assert [item["run_id"] for item in latest_report["runs"]["data"]["items"]] == [run1, run2]
    assert latest_report["problems"]["scope"]["run_id"] == run2
    assert latest_report["turns"]["scope"]["run_id"] == run2
    assert latest_report["overview"]["scope"]["run_id"] == run2
    assert latest_report["detail"]["scope"]["run_id"] == run2
    assert latest_report["ancestry"]["scope"]["run_id"] == run2

    explicit_report = run_sdk_async(inspect_mod["inspect_recording"](path, run1, True), timeout=20)
    assert set(explicit_report) == expected_keys | {"payload"}
    assert explicit_report["problems"]["scope"]["run_id"] == run1
    assert explicit_report["payload"]["scope"]["run_id"] == run1


def test_mcp_explain_turn_returns_metadata_only_host_events(tmp_path):
    from evidattice import BehaviorRecorder

    path = tmp_path / "mcp-host-events.sqlite"
    secret = "MCP_SECRET_BODY_DO_NOT_LEAK"
    with BehaviorRecorder(path) as br:
        with br.scenario("mcp-scenario") as sc:
            turn_id = sc.turn_id
            with sc.operation("step"):
                pass
            sc.measure("payload_metric", secret, unit="bytes")
            sc.check("limit", "fail", reason="over_limit")

    handle = _Recording(path, allow_content=False)
    explained = handle.call("explain_turn", {"turn_id": turn_id})
    assert explained["ok"] is True
    assert secret not in json.dumps(explained)
    host_events = explained["data"]["host_events"]
    assert [(ev["kind"], ev["name"], ev["state"]) for ev in host_events] == [
        ("host.operation", "step", "ok"),
        ("host.measurement", "payload_metric", "present"),
        ("host.check", "limit", "fail"),
    ]
    assert host_events[2].get("reason") == "over_limit"


def test_mcp_proxy_payload_refs_local_graph_and_instructions(tmp_path, run_sdk_async):
    from evidattice import AgentRecorder
    from evidattice._mcp_inspect import _INSTRUCTIONS, _TOOLS

    # Verify proxy navigation note, tool call order, and <=2000 char bound.
    assert "summarize_problems" in _TOOLS["find_turns"][2]
    assert "payload_ref" in _INSTRUCTIONS and "result_payload_ref" in _INSTRUCTIONS
    assert len(_INSTRUCTIONS) <= 2000
    positions = [_INSTRUCTIONS.find(name) for name in ("gate", "find_turns", "explain_turn", "trace_back")]
    assert all(pos >= 0 for pos in positions) and positions == sorted(positions)

    # 1. 0-turn content proxy recording -> summarize_problems -> read_payload over live MCP server.
    proxy_path = tmp_path / "proxy-live-mcp.sqlite"
    req_secret = "MCP_PROXY_REQ_SECRET_91"
    res_secret = "MCP_PROXY_RES_SECRET_92"
    prec = Recorder(
        proxy_path, capture="content",
        coverage={"producers": {"model": None, "host": None, "mcp": "mfr.proxy"}, "model_complete": False},
    )
    try:
        op = prec.start_operation(scope=prec.capture_scope(), client_id="proxy", method="tools/call",
                                  name="lookup", arguments={"q": req_secret})
        assert op.status == "accepted"
        assert prec.finish_operation(op.ticket, status="ok", result={"value": res_secret}).status == "accepted"
    finally:
        assert prec.close().portable

    # 2. Local tool + non-text refuse reply -> trace_back / explain_turn -> read_payload over live MCP server.
    local_path = tmp_path / "local-refuse-mcp.sqlite"
    local_secret = "MCP_LOCAL_RESULT_SECRET_93"
    refuse_secret = "MCP_REFUSE_DICT_SECRET_94"
    with AgentRecorder(local_path, capture="content", strict=True) as arec:
        conv = arec.conversation("mcp-local")
        with conv.turn("local-and-refuse"):
            with conv.model_call({"messages": [{"role": "user", "content": "both"}]}) as c1:
                c1.done({"tool_calls": [
                    {"id": "tc_l", "name": "echo", "arguments": {"v": 1}},
                    {"id": "tc_r", "name": "rm", "arguments": {"v": 2}},
                ]})
            ch_l, ch_r = c1.choice(c1.tool_calls[0]), c1.choice(c1.tool_calls[1])
            with ch_l.run(local=True) as att:
                att.call(lambda: local_secret)
            m_l = att.answer({"role": "tool", "tool_call_id": "tc_l", "content": local_secret})
            m_r = ch_r.refuse({"role": "tool", "tool_call_id": "tc_r", "content": {"denied": refuse_secret}})
            with conv.model_call({"messages": [{"role": "user", "content": "both"}, dict(m_l), dict(m_r)]}) as c2:
                c2.done({"content": "done"})

    async def scenario():
        async with client(proxy_path, tmp_path, allow_content=True) as native:
            turns = await call(native, "find_turns")
            assert turns["data"]["items"] == []
            probs = await call(native, "summarize_problems")
            assert req_secret not in json.dumps(probs) and res_secret not in json.dumps(probs)
            loc = next(d["location"] for d in probs["data"]["diagnostics"] if d["code"] == "unattributed_operation")
            req_p = await call(native, "read_payload", {"artifact_id": loc["payload_ref"]})
            res_p = await call(native, "read_payload", {"artifact_id": loc["result_payload_ref"]})
            assert req_secret in req_p["data"]["text"] and res_secret in res_p["data"]["text"]

        async with client(local_path, tmp_path, allow_content=True) as native:
            turns = await call(native, "find_turns")
            turn_id = turns["data"]["items"][0]["turn"]["turn_id"]
            overview = await call(native, "explain_turn", {"turn_id": turn_id})
            call2 = overview["data"]["calls"][1]
            detail = await call(native, "explain_turn", {"turn_id": turn_id, "model_call_id": call2["model_call_id"]})
            traced = await call(native, "trace_back", {"request_event_id": call2["request_event_ids"][0]})
            for payload_free in (detail, traced):
                raw_json = json.dumps(payload_free)
                assert local_secret not in raw_json and refuse_secret not in raw_json
            traced_results = [e for e in traced["data"]["events"] if e["kind"] == "host.tool_result"]
            traced_dispatches = [e for e in traced["data"]["events"] if e["kind"] == "host.dispatch"]
            assert len(traced_results) == 2 and len(traced_dispatches) == 2
            texts = [
                (await call(native, "read_payload", {"artifact_id": ev["payload_ref"]}))["data"]["text"]
                for ev in traced_results
            ]
            assert any(local_secret in t for t in texts) and any(refuse_secret in t for t in texts)

    run_sdk_async(scenario())
