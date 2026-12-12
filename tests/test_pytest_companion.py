"""Exercise a real SDK workload and a portable mixed-source pytest companion."""

from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
import shutil
import sqlite3

import pytest

from tests.test_pytest_distributed import _CONTROLLER_REPORTS
from tests.test_pytest_scope import _portable_read, _run_pytest, _source_hashes, _suite


_ORDINARY_TESTS = '''
import pytest


@pytest.mark.evidattice(scenario="mixed.primary", version="08", params={"payload": "approved"})
@pytest.mark.parametrize("payload", [pytest.param("synthetic-private-param-token", id="token=synthetic-private-param-token")])
def test_primary(echo, payload):
    assert payload
    assert echo("primary") == "primary"


@pytest.mark.evidattice(scenario="mixed.neighbor")
def test_neighbor(echo):
    assert echo("neighbor") == "neighbor"
'''


_HARNESS = '''
import asyncio
from contextlib import closing
from enum import Enum
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

from mcp import Client
from mcp.server import Server
import mcp_types as types
import pytest

from evidattice import Recorder
from evidattice.integrations.mcp_client import OperationEvidence, wrap_mcp
from evidattice.pytest_scope import authorize_mcp_turn, bind_mcp_turn, capture_scope


_STEM = Path(os.environ["PYTEST_SCOPE_FIXTURE_REPORT"]).stem
_PREVIOUS = None
_CONTROLS_PATH = Path("revision9-controls.json")
_CONTROLS = json.loads(_CONTROLS_PATH.read_text()) if _CONTROLS_PATH.is_file() else {}


def pytest_runtest_logreport(report):
    _reports.append([report.nodeid, report.when, report.outcome])


@pytest.fixture
def echo(request):
    global _PREVIOUS
    mode = request.node.originalname.removeprefix("test_")
    retry = request.node.execution_count if _CONTROLS.get("retry_primary") and mode == "primary" else 0
    key = f"{mode}-{retry}" if retry else mode
    suffix = ""
    if mode == "primary" and _CONTROLS.get("private_filename"):
        copied = request.node.callspec.params["payload"]
        if isinstance(copied, Enum):
            copied = copied.value
        suffix = f"--{copied}"
    elif mode == "primary" and _CONTROLS.get("private_filename_id"):
        suffix = f"--{request.node.callspec.id}"
    filename_key = f"{key}{suffix}"
    if suffix and _CONTROLS.get("glued_filename"):
        filename_key = f"{mode}{suffix.removeprefix('--')}{retry or ''}"
    path = Path(f"{_STEM}-{filename_key}.sqlite").resolve()
    slot = _CONTROLS.get("primary_slot", "legacy") if mode == "primary" else "legacy"
    rec = Recorder(path, capture="metadata", coverage={"producers": {
        "model": "fixture.model", "host": "fixture.host", "mcp": "fixture.mcp",
    }})
    operations = []
    turn_ids = []
    authorizations = []

    async def call(text, slot):
        async def peer(context, params):
            value = params.arguments["text"]
            operations.append(["peer", params.name, value])
            return types.CallToolResult(content=[types.TextContent(type="text", text=value)], is_error=False)

        async def listing(context, params):
            return types.ListToolsResult(tools=[types.Tool(name="echo", input_schema={
                "type": "object", "properties": {"text": {"type": "string"}},
            })])

        async with Client(Server("companion-fixture", on_call_tool=peer, on_list_tools=listing)) as native:
            operations.append(["client", "entered"])
            adapter = wrap_mcp(rec, native, client_id="fixture.mcp")
            native_turn = rec.turn("approved fixture prompt", conditions={"channel": "fixture"})
            with authorize_mcp_turn(native_turn, slot=slot) as (turn, authorization):
                assert turn.receipt.status == "accepted"
                turn_ids.append(turn.receipt.turn_id)
                authorizations.append(authorization)
                if text == "other-turn" and _CONTROLS.get("distractor_observation"):
                    with rec.dispatch(action="local", name="distractor-only", arguments={}) as dispatch:
                        assert dispatch.receipt.status == "accepted"
                evidence = OperationEvidence()
                result = await adapter.call_tool("echo", {"text": text}, evidence=evidence)
                assert evidence.start.status == evidence.terminal.status == "accepted"
                assert evidence.start.turn_id == evidence.terminal.turn_id == turn_ids[-1]
                operations.append(["result", result.content[0].text])
        operations.append(["client", "exited"])
        return result.content[0].text

    def invoke(text):
        return asyncio.run(asyncio.wait_for(call(text, slot), 10))

    yield invoke
    assert len(authorizations) == 1
    authorization = authorizations[0]
    live = capture_scope() is not None
    if not suffix and not _CONTROLS.get("neutral_filename"):
        assert (authorization is not None) == (live and slot == "legacy")
    assert asyncio.run(asyncio.wait_for(call("other-turn", "undeclared"), 10)) == "other-turn"
    assert authorizations[1] is None
    assert bind_mcp_turn(path, authorization=authorization) is None  # still open
    closed = rec.close(timeout=3)
    assert closed.writer_stopped and closed.portable
    before = sha256(path.read_bytes()).hexdigest()
    if live:
        prior_capture_file = Path(f"capture-off-{filename_key}.sqlite").resolve()
        with closing(sqlite3.connect(prior_capture_file.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
            other_run, = reader.execute("SELECT run_id FROM runs").fetchone()
        assert bind_mcp_turn(prior_capture_file, authorization=authorization) is None
        assert bind_mcp_turn(path, authorization=authorization, run_id=other_run) is None
        assert bind_mcp_turn(path, authorization=authorization, turn_id=turn_ids[1]) is None
        if mode == "neighbor":
            previous_path, expired_authorization = _PREVIOUS
            assert bind_mcp_turn(previous_path, authorization=expired_authorization) is None
    assert bind_mcp_turn(path, authorization=authorizations[1]) is None
    valid = bind_mcp_turn(path, authorization=authorization)
    if not suffix and not _CONTROLS.get("neutral_filename"):
        assert bool(valid) == (live and slot == "legacy")
    replay = bind_mcp_turn(path, authorization=authorization)
    assert replay is None or replay == valid
    _PREVIOUS = path, authorization
    after = sha256(path.read_bytes()).hexdigest()
    assert before == after
    Path(f"{_STEM}-{key}.observation.json").write_text(json.dumps({
        "native": operations, "file": path.name, "turn_ids": turn_ids,
        "before": before, "after": after, "bound": valid,
        "invalid_rejected": live, "replay_bound": replay is not None,
    }, indent=2))
    if retry == 1:
        pytest.fail("synthetic teardown retry")
'''


def _read(path):
    return json.loads(path.read_text())


def _hash(path):
    return sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("scheduler", ["serial", "load"])
def test_pytest_companion_binds_only_the_authorized_closed_mcp_turn(tmp_path, scheduler):
    from evidattice.pytest_scope import reconcile_companion, reconcile_manifests

    directory = tmp_path / "suite"
    _suite(directory, {"test_mixed_sources.py": _ORDINARY_TESTS}, _HARNESS + _CONTROLLER_REPORTS)
    (directory / "pytest.ini").write_text("[pytest]\nmarkers =\n    evidattice: approved pytest identity\n")
    inventory = directory / "inventory.json"
    inventory.write_text(json.dumps({"schema": 1, "required": [
        {"scenario": "mixed.primary", "version": "08", "variant": {"payload": "approved"},
         "mcp_slots": ["legacy"]},
        {"scenario": "mixed.neighbor", "mcp_slots": ["legacy"]},
    ]}))
    before_sources = _source_hashes(directory)
    common = ("-p", "xdist", "-n", "1", "--dist=load") if scheduler == "load" else ()
    off, native_off, _ = _run_pytest(directory, "capture-off", options=common)
    on, native_on, recording = _run_pytest(
        directory, "capture-on", build="candidate-build",
        options=(*common, f"--evidattice-inventory={inventory}"),
    )
    assert (off.returncode, on.returncode, native_off) == (0, 0, native_on), (off.stdout, on.stdout, on.stderr)
    assert any("token=synthetic-private-param-token" in row[0] for row in native_on["phases"])
    assert before_sources == _source_hashes(directory)

    start_path = recording.with_suffix(".sqlite.start.json")
    final_path = recording.with_suffix(".sqlite.final.json")
    companion_path = recording.with_suffix(".sqlite.companion.json")
    companion, start, final = map(_read, (companion_path, start_path, final_path))
    assert companion["schema"] == 1
    assert companion["kind"] == "pytest-companion"
    assert companion["manifest_id"] == start["manifest_id"] == final["manifest_id"]
    assert companion["start_sha256"] == _hash(start_path)
    assert companion["final_sha256"] == _hash(final_path)
    assert companion["build_id"] == "candidate-build"
    assert companion["issues"] == []
    assert b"synthetic-private-param-token" not in companion_path.read_bytes()
    assert final["coverage"]["status"] == "observed"
    assert reconcile_manifests(start_path, final_path, inventory_path=inventory) == final["coverage"]

    v7_source, = final["sources"]
    behavior_path = directory / v7_source["path"]
    behavior_before = _hash(behavior_path)
    assert behavior_before == v7_source["sha256"]
    by_scenario = {entry["scenario"]: entry for entry in final["collection"]}
    indexed = {row["owner"]["scenario"]: row for row in companion["mappings"]}
    assert set(indexed) == {"mixed.primary", "mixed.neighbor"}
    assert len(companion["mappings"]) == len(indexed)
    evidence = {}
    with _portable_read(behavior_path, tmp_path / "behavior-readback") as reader:
        assert reader.execute("SELECT run_id,project_id,suite_id,build_id FROM runs").fetchall() == [
            (v7_source["run_id"], "local", "default", "candidate-build"),
        ]
        for mode, version, parameters in (("primary", "08", {"payload": "approved"}), ("neighbor", "1", {})):
            scenario = f"mixed.{mode}"
            entry = by_scenario[scenario]
            attempt, = [row for row in final["attempts"] if row["slot"] == entry["slot"]]
            conditions = {"scope": "test", "parameters": parameters}
            recorded, = reader.execute(
                "SELECT conditions_json FROM scenario_executions WHERE run_id=? AND execution_id=? "
                "AND scenario_id=? AND scenario_version=? AND ended_at IS NOT NULL",
                (v7_source["run_id"], attempt["execution_id"], scenario, version),
            ).fetchone()
            assert json.loads(recorded) == conditions
            source, owner = (indexed[scenario][key] for key in ("source", "owner"))
            assert owner == {
                "project_id": "local", "suite_id": "default", "suite_run_id": start["manifest_id"],
                "logical_execution_id": entry["slot"], "attempt_id": attempt["id"], "execution_id": attempt["execution_id"],
                "behavior_run_id": v7_source["run_id"], "behavior_source_slot": v7_source["slot"],
                "scenario": scenario, "version": version, "conditions": conditions,
            }
            off_case, on_case = (_read(directory / f"capture-{which}-{mode}.observation.json") for which in ("off", "on"))
            assert off_case["native"] == on_case["native"] == [
                ["client", "entered"], ["peer", "echo", mode], ["result", mode], ["client", "exited"],
                ["client", "entered"], ["peer", "echo", "other-turn"], ["result", "other-turn"], ["client", "exited"],
            ]
            assert off_case["bound"] is None and on_case["bound"] == source and on_case["invalid_rejected"]
            legacy_path = directory / on_case["file"]
            assert source == {
                "slot": "legacy", "profile": "mcp", "path": legacy_path.name, "size": legacy_path.stat().st_size,
                "sha256": on_case["before"], "run_id": source["run_id"], "turn_id": on_case["turn_ids"][0],
            }
            assert on_case["before"] == on_case["after"] == _hash(legacy_path)
            assert not list(directory.glob(legacy_path.name + "-*"))
            with closing(sqlite3.connect(legacy_path.as_uri() + "?mode=ro&immutable=1", uri=True)) as legacy:
                assert legacy.execute("PRAGMA user_version").fetchone() == (6,)
                assert legacy.execute("PRAGMA integrity_check").fetchone() == ("ok",)
                assert legacy.execute("SELECT run_id,close_state FROM runs").fetchall() == [(source["run_id"], "clean")]
                expected = {(turn, '{"channel":"fixture"}') for turn in on_case["turn_ids"]}
                assert set(legacy.execute("SELECT turn_id,conditions_json FROM turns WHERE run_id=?", (source["run_id"],))) == expected
                assert set(legacy.execute("SELECT turn_id,status FROM operations WHERE run_id=?", (source["run_id"],))) == {
                    (turn, "ok") for turn in on_case["turn_ids"]
                }
            evidence[mode] = {"source": source, "owner": owner, "distractor_turn_id": on_case["turn_ids"][1]}
    assert len({case["owner"]["attempt_id"] for case in evidence.values()}) == 2

    reopened = reconcile_companion(start_path, final_path, companion_path, inventory_path=inventory)
    assert reopened == companion
    primary = indexed["mixed.primary"]
    neighbor = indexed["mixed.neighbor"]
    wrong = {
        "neighbor-owner": {**primary, "owner": neighbor["owner"]},
        "different-turn": {**primary, "source": {**primary["source"], "turn_id": evidence["primary"]["distractor_turn_id"]}},
        "wrong-run": {**primary, "source": {**primary["source"], "run_id": neighbor["source"]["run_id"]}},
        "wrong-file": {**primary, "source": {**primary["source"], "path": neighbor["source"]["path"]}},
        "wrong-digest": {**primary, "source": {**primary["source"], "sha256": neighbor["source"]["sha256"]}},
        "undeclared-slot": {**primary, "source": {**primary["source"], "slot": "undeclared"}},
        "wrong-size-type": {**primary, "source": {**primary["source"], "size": True}},
    }
    rejections = {}
    for label, forged in wrong.items():
        forgery = directory / f"wrong-{label}.companion.json"
        forgery.write_text(json.dumps({**companion, "mappings": [forged, neighbor]}))
        rejected = reconcile_companion(start_path, final_path, forgery, inventory_path=inventory)
        assert rejected["mappings"] == [neighbor] and rejected["issues"], label
        rejections[label] = rejected["issues"]

    # Even rewriting the matching controller claim cannot supply the missing live witness.
    for label in ("neighbor-owner", "different-turn"):
        forged = wrong[label]
        amended = deepcopy(final)
        primary_id = primary["owner"]["attempt_id"]
        claimed_id = forged["owner"]["attempt_id"]
        next(row for row in amended["attempts"] if row["id"] == primary_id).pop("mcp_turns")
        claimant = next(row for row in amended["attempts"] if row["id"] == claimed_id)
        claimant.setdefault("mcp_turns", []).append(forged["source"])
        amended_final = directory / f"amended-{label}.final.json"
        amended_final.write_text(json.dumps(amended))
        forgery = directory / f"amended-{label}.companion.json"
        forgery.write_text(json.dumps({**companion, "final_sha256": _hash(amended_final),
                                      "mappings": [forged, neighbor]}))
        rejected = reconcile_companion(start_path, amended_final, forgery, inventory_path=inventory)
        assert rejected["mappings"] == [neighbor] and "companion_claim_unverified" in rejected["issues"], label
        rejections[f"amended-{label}"] = rejected["issues"]

    duplicate = directory / "duplicate.companion.json"
    duplicate.write_text(json.dumps({**companion, "mappings": [*companion["mappings"], deepcopy(primary)]}))
    reread = reconcile_companion(start_path, final_path, duplicate, inventory_path=inventory)
    assert reread["mappings"] == reopened["mappings"] and reread["issues"]
    assert _hash(behavior_path) == behavior_before
    for case in evidence.values():
        source = case["source"]
        assert source["sha256"] == _hash(directory / source["path"])
    (directory / "companion-fixture.json").write_text(json.dumps({
        "scheduler": scheduler, "native_report": native_on, "original_body_source_hash": before_sources["test_mixed_sources.py"],
        "source_hashes_before": before_sources, "source_hashes_after": _source_hashes(directory),
        "behavior_sha256_before": behavior_before, "behavior_sha256_after": _hash(behavior_path),
        "cases": evidence, "invalid_companions": rejections, "replay_issues": reread["issues"],
    }, indent=2))


_PRIMARY = {"scenario": "mixed.primary", "version": "08", "variant": {"payload": "approved"}}
_NEIGHBOR = {"scenario": "mixed.neighbor", "mcp_slots": ["legacy"]}
_MCP_REQUEST = {"source_id": "fixture.mcp", "kind": "mcp.request"}
_DISTRACTOR = {"source_id": "fixture.host", "kind": "host.dispatch"}
_PRIVATE_FILENAME = b"synthetic-private-param-token"


def _required_primary(observation, *, authorize=True):
    return {
        **_PRIMARY,
        **({"mcp_slots": ["legacy"]} if authorize else {}),
        "sources": [{"slot": "attempt", "profile": "pytest"},
                    {"slot": "legacy", "profile": "mcp", "observations": [observation]}],
    }


def _revision9_run(directory, primary, *, scheduler="serial", controls=None, test_source=_ORDINARY_TESTS):
    _suite(directory, {"test_mixed_sources.py": test_source}, _HARNESS + _CONTROLLER_REPORTS)
    (directory / "pytest.ini").write_text("[pytest]\nmarkers =\n    evidattice: approved pytest identity\n")
    if controls:
        (directory / "revision9-controls.json").write_text(json.dumps(controls))
    inventory = directory / "inventory.json"
    inventory.write_text(json.dumps({"schema": 1, "required": [primary, _NEIGHBOR]}))
    before = _source_hashes(directory)
    options = ("-p", "xdist", "-n", "1", "--dist=load") if scheduler == "load" else ()
    if controls and controls.get("retry_primary"):
        options += ("-p", "pytest_rerunfailures", "--reruns", "1")
    off, native_off, _ = _run_pytest(directory, "capture-off", options=options)
    on, native_on, recording = _run_pytest(directory, "capture-on", build="candidate-build",
                                         options=(*options, f"--evidattice-inventory={inventory}"))
    assert (off.returncode, on.returncode, native_off) == (0, 0, native_on)
    assert _source_hashes(directory) == before
    for off_file in sorted(directory.glob("capture-off-*.observation.json")):
        on_file = directory / off_file.name.replace("capture-off-", "capture-on-", 1)
        observed_off, observed_on = map(_read, (off_file, on_file))
        assert observed_off["native"] == observed_on["native"]
        assert observed_off["bound"] is None
        for observed in (observed_off, observed_on):
            assert _hash(directory / observed["file"]) == observed["before"] == observed["after"]
    start, final, companion = (recording.with_suffix(f".sqlite.{kind}.json")
                               for kind in ("start", "final", "companion"))
    return inventory, start, final, companion, native_on


def _database_hashes(directory):
    databases = {}
    for file in sorted(directory.iterdir()):
        if file.is_file():
            with file.open("rb") as stream:
                is_sqlite = stream.read(16) == b"SQLite format 3\x00"
            if is_sqlite or file.suffix == ".sqlite":
                databases[file.name] = _hash(file)
    return databases


def _revision9_witness(directory, case, files, hashes, native, **observations):
    _, _, final, _ = files
    assert _database_hashes(directory) == hashes
    source, = _read(final)["sources"]
    assert hashes[source["path"]] == source["sha256"]
    (directory / "revision9-witness.json").write_text(json.dumps({
        "case": case, "scheduler": _read(final)["scheduler"], "native_report": native,
        "original_body_source_hash": _hash(directory / "test_mixed_sources.py"),
        "source_hashes_before": hashes, "source_hashes_after": _database_hashes(directory),
        **observations,
    }, indent=2))


def _requirements(result):
    return {row["scenario"]: (row["status"], row["attempts"]) for row in result["requirements"]}


def _owner_attempt(final, scenario):
    slot, = [row["slot"] for row in final["collection"] if row["scenario"] == scenario]
    attempt, = [row["id"] for row in final["attempts"] if row["slot"] == slot]
    return attempt


@pytest.mark.parametrize("scheduler", ["serial", "load"])
def test_pytest_companion_credits_required_mcp_turn(tmp_path, scheduler):
    from evidattice.pytest_scope import reconcile_manifests

    directory = tmp_path / "suite"
    *files, native = _revision9_run(directory, _required_primary(_MCP_REQUEST), scheduler=scheduler)
    inventory, start, final, companion = files
    hashes = _database_hashes(directory)
    published = _read(final)
    reopened = reconcile_manifests(start, final, inventory_path=inventory)
    primary = _read(directory / "capture-on-primary.observation.json")["file"]
    neighbor = _read(directory / "capture-on-neighbor.observation.json")["file"]
    controls = {}
    # Read damaged deliveries from separate directories, leaving both original profiles untouched.
    for case in ("missing", "damaged", "substituted"):
        delivery = directory / f"delivery-{case}"
        delivery.mkdir()
        for file in (*files, *(directory / name for name in hashes if name != primary)):
            shutil.copyfile(file, delivery / file.name)
        if case == "damaged":
            (delivery / primary).write_bytes((directory / primary).read_bytes()[:1024])
        elif case == "substituted":
            shutil.copyfile(directory / neighbor, delivery / primary)
        controls[case] = reconcile_manifests(delivery / start.name, delivery / final.name,
                                            inventory_path=delivery / inventory.name)
    _revision9_witness(directory, "required-source", files, hashes, native, published=published["coverage"],
                       reopened=reopened, companion=_read(companion), delivery_controls=controls)
    expected = {name: ("observed", [_owner_attempt(published, name)]) for name in ("mixed.primary", "mixed.neighbor")}
    assert reopened == published["coverage"]
    assert reopened["status"] == "observed" and _requirements(reopened) == expected
    expected["mixed.primary"] = ("unknown", [])
    for case, result in controls.items():
        assert result["status"] == "unknown" and _requirements(result) == expected, case


@pytest.mark.parametrize("case", ["distractor-observation", "missing-authorization"])
def test_pytest_companion_requires_turn_observation_and_authorization(tmp_path, case):
    from evidattice.pytest_scope import reconcile_manifests

    distractor = case == "distractor-observation"
    controls = {"distractor_observation": True} if distractor else {"primary_slot": "undeclared"}
    directory = tmp_path / "suite"
    primary = _required_primary(_DISTRACTOR if distractor else _MCP_REQUEST, authorize=distractor)
    *files, native = _revision9_run(directory, primary, controls=controls)
    inventory, start, final, companion = files
    hashes = _database_hashes(directory)
    published = _read(final)
    observed = _read(directory / "capture-on-primary.observation.json")
    path = directory / observed["file"]
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        events = reader.execute("SELECT turn_id, source_id, kind FROM observed_events ORDER BY turn_id, sequence").fetchall()
    target, other = observed["turn_ids"]
    assert (target, "fixture.mcp", "mcp.request") in events
    assert (target, "fixture.host", "host.dispatch") not in events
    if distractor:
        assert (other, "fixture.host", "host.dispatch") in events
        assert observed["bound"]["turn_id"] == target
    else:
        assert observed["bound"] is None
    reopened = reconcile_manifests(start, final, inventory_path=inventory)
    _revision9_witness(directory, case, files, hashes, native, published=published["coverage"],
                       reopened=reopened, companion=_read(companion), events=events)
    assert reopened == published["coverage"]
    assert reopened["status"] == "unknown" and _requirements(reopened) == {
        "mixed.primary": ("unknown", []),
        "mixed.neighbor": ("observed", [_owner_attempt(published, "mixed.neighbor")]),
    }


def test_pytest_companion_rejects_stale_physical_attempt_label(tmp_path):
    from evidattice.pytest_scope import reconcile_companion

    directory = tmp_path / "suite"
    *files, native = _revision9_run(directory, {**_PRIMARY, "mcp_slots": ["legacy"]},
                                    controls={"retry_primary": True})
    inventory, start, final, companion = files
    hashes = _database_hashes(directory)
    published, manifest = map(_read, (companion, final))
    primary_slot, = [row["slot"] for row in manifest["collection"] if row["scenario"] == "mixed.primary"]
    primary = [row for row in manifest["attempts"] if row["slot"] == primary_slot]
    assert len(primary) == 2
    assert [row["state"] for row in primary] == ["rerun", "completed"]
    first, latest = primary
    native_retry = [row for row in native["phases"] if row[0].split("[", 1)[0].endswith("::test_primary")]
    assert [row[2] for row in native_retry if row[1] == "call"] == ["passed", "passed"]
    assert [row[2] for row in native_retry if row[1] == "teardown"] == ["passed", "rerun"]
    reopened = reconcile_companion(start, final, companion, inventory_path=inventory)
    assert reopened == published
    latest_claim, = [row for row in published["mappings"] if row["owner"]["attempt_id"] == latest["id"]]
    neighbor, = [row for row in published["mappings"] if row["owner"]["scenario"] == "mixed.neighbor"]
    assert first["id"] in {row["owner"]["attempt_id"] for row in published["mappings"]}
    controls = {}
    for case in ("stale-report", "amended-label"):
        wrong_final = deepcopy(manifest)
        wrong_final["attempts"] = [row for row in wrong_final["attempts"] if row["id"] != first["id"]]
        next(row for row in wrong_final["attempts"] if row["id"] == latest["id"])["id"] = first["id"]
        wrong_claim = latest_claim
        if case == "amended-label":
            next(row for row in wrong_final["slots"] if row["slot"] == primary_slot)["attempts"] = [first["id"]]
            wrong_claim = {**latest_claim, "owner": {**latest_claim["owner"], "attempt_id": first["id"]}}
        altered_final = directory / f"{case}.final.json"
        altered_final.write_text(json.dumps(wrong_final))
        altered_companion = directory / f"{case}.companion.json"
        altered_companion.write_text(json.dumps({**published, "final_sha256": _hash(altered_final),
                                                "mappings": [wrong_claim, neighbor]}))
        controls[case] = reconcile_companion(start, altered_final, altered_companion, inventory_path=inventory)
    _revision9_witness(directory, "physical-attempt", files, hashes, native, published=published,
                       reopened=reopened, controls=controls, earlier_id=first["id"], actual_id=latest["id"])
    for case, result in controls.items():
        assert result["mappings"] == [neighbor] and result["issues"], case


def test_pytest_companion_keeps_private_parameter_out_of_source_path(tmp_path):
    from evidattice.pytest_scope import reconcile_companion

    directory = tmp_path / "suite"
    *files, native = _revision9_run(directory, {**_PRIMARY, "mcp_slots": ["legacy"]},
                                    controls={"private_filename": True})
    inventory, start, final, companion = files
    hashes = _database_hashes(directory)
    pathname = _read(directory / "capture-on-primary.observation.json")["file"]
    assert _PRIVATE_FILENAME in pathname.encode() and (directory / pathname).is_file()
    published = _read(companion)
    reopened = reconcile_companion(start, final, companion, inventory_path=inventory)
    _revision9_witness(directory, "private-filename", files, hashes, native, published=published,
                       reopened=reopened, private_path_exists=True)
    # The raw value stays in the native name and reports, never in portable attribution.
    assert _PRIVATE_FILENAME in json.dumps(native).encode()
    assert all(_PRIVATE_FILENAME not in path.read_bytes() for path in (start, final, companion))
    assert _PRIVATE_FILENAME not in json.dumps(reopened).encode()
    published_neighbor, = [row for row in published["mappings"] if row["owner"]["scenario"] == "mixed.neighbor"]
    reopened_neighbor, = [row for row in reopened["mappings"] if row["owner"]["scenario"] == "mixed.neighbor"]
    assert published_neighbor == reopened_neighbor


_APPROVED_STRING_CASE = _ORDINARY_TESTS.replace('id="token=synthetic-private-param-token"', 'id="approved-case"')
_APPROVED_ENUM_CASE = _APPROVED_STRING_CASE.replace('import pytest\n', '''from enum import StrEnum

import pytest


class Private(StrEnum):
    COPY = "synthetic-private-param-token"
''').replace('pytest.param("synthetic-private-param-token",', 'pytest.param(Private.COPY,')
_ONE_CHARACTER_CASE = _APPROVED_STRING_CASE.replace('pytest.param("synthetic-private-param-token",', 'pytest.param("a",')
_SAME_SCOPE_ITEMS = _ORDINARY_TESTS + '''

@pytest.mark.evidattice(scenario="mixed.primary", version="08", params={"payload": "approved"})
@pytest.mark.parametrize("payload", [pytest.param("synthetic-private-param-token", id="sibling-case")])
def test_primary_sibling(echo, payload):
    assert payload
    assert echo("sibling") == "sibling"
'''


def _revision10_witness(directory, case, files, hashes, native, **results):
    _, _, final, _ = files
    assert _database_hashes(directory) == hashes
    for source in _read(final)["sources"]:
        assert hashes[source["path"]] == source["sha256"]
    (directory / "revision10-witness.json").write_text(json.dumps({
        "case": case, "scheduler": _read(final)["scheduler"], "native_report": native,
        "original_body_source_hash": _hash(directory / "test_mixed_sources.py"),
        "source_hashes_before": hashes, "source_hashes_after": _database_hashes(directory),
        **results,
    }, indent=2))


def _graft(directory, case, document, companion, mappings):
    final = directory / f"grafted-{case}.final.json"
    final.write_text(json.dumps(document))
    amended = directory / f"grafted-{case}.companion.json"
    amended.write_text(json.dumps({**companion, "manifest_id": document["manifest_id"],
                                   "start_sha256": document["start_sha256"], "final_sha256": _hash(final),
                                   "mappings": mappings}))
    return final, amended


def test_pytest_companion_rejects_cross_suite_run_graft(tmp_path):
    from evidattice.pytest_scope import reconcile_companion, reconcile_manifests

    directory = tmp_path / "suite"
    required = _required_primary(_MCP_REQUEST)
    *files, native = _revision9_run(directory, required)
    inventory, start, final, companion = files
    *other, native_other = _revision9_run(directory / "alternate", required)
    alternate_inventory, alternate_start, alternate_final, alternate_companion = other
    first, second = _read(start), _read(alternate_start)
    assert first["manifest_id"] != second["manifest_id"]
    for key in ("build_id", "inventory_sha256", "collection"):
        assert first[key] == second[key]
    assert native == native_other
    assert _hash(directory / "test_mixed_sources.py") == _hash(directory / "alternate/test_mixed_sources.py")
    hashes = _database_hashes(directory)
    alternate_hashes = _database_hashes(directory / "alternate")
    published = _read(companion)
    alternate_published = _read(alternate_companion)
    assert len(published["mappings"]) == len(alternate_published["mappings"]) == 2
    wrong_id = second["manifest_id"]
    amended_final, amended_companion = _graft(
        directory, "suite", {**_read(final), "manifest_id": wrong_id, "start_sha256": _hash(alternate_start)},
        published, [{**row, "owner": {**row["owner"], "suite_run_id": wrong_id}} for row in published["mappings"]],
    )
    rejected = reconcile_companion(alternate_start, amended_final, amended_companion, inventory_path=inventory)
    coverage = reconcile_manifests(alternate_start, amended_final, inventory_path=inventory)
    reopened = reconcile_companion(start, final, companion, inventory_path=inventory)
    alternate_reopened = reconcile_companion(alternate_start, alternate_final, alternate_companion,
                                            inventory_path=alternate_inventory)
    assert reopened == published and alternate_reopened == alternate_published
    assert _database_hashes(directory / "alternate") == alternate_hashes
    _revision10_witness(directory, "suite-run", files, hashes, native, published=published, reopened=reopened,
                        grafted=rejected, grafted_coverage=coverage, alternate_reopened=alternate_reopened,
                        alternate_source_hashes=alternate_hashes)
    assert rejected["mappings"] == [] and rejected["issues"]
    neighbor_id = _owner_attempt(_read(final), "mixed.neighbor")
    assert _requirements(coverage) == {"mixed.primary": ("unknown", []), "mixed.neighbor": ("observed", [neighbor_id])}


def test_pytest_companion_rejects_equal_identity_slot_graft(tmp_path):
    from evidattice.pytest_scope import reconcile_companion

    directory = tmp_path / "suite"
    *files, native = _revision9_run(directory, {**_PRIMARY, "mcp_slots": ["legacy"]}, test_source=_SAME_SCOPE_ITEMS)
    inventory, start, final, companion = files
    hashes = _database_hashes(directory)
    manifest, published = _read(final), _read(companion)
    indexed = {row["source"]["path"]: row for row in published["mappings"]}
    primary = indexed["capture-on-primary.sqlite"]
    sibling = indexed["capture-on-primary_sibling.sqlite"]
    actual_slot = primary["owner"]["logical_execution_id"]
    wrong_slot = sibling["owner"]["logical_execution_id"]
    assert actual_slot != wrong_slot
    for key in ("scenario", "version", "conditions"):
        assert primary["owner"][key] == sibling["owner"][key]
    amended_manifest = deepcopy(manifest)
    attempt_id = primary["owner"]["attempt_id"]
    next(row for row in amended_manifest["attempts"] if row["id"] == attempt_id)["slot"] = wrong_slot
    old_ledger = next(row for row in amended_manifest["slots"] if row["slot"] == actual_slot)
    old_ledger["attempts"].remove(attempt_id)
    old_ledger["state"] = "never_started"
    next(row for row in amended_manifest["slots"] if row["slot"] == wrong_slot)["attempts"].append(attempt_id)
    amended_final, amended_companion = _graft(directory, "slot", amended_manifest, published, [
        {**row, "owner": {**row["owner"], "logical_execution_id": wrong_slot}} if row == primary else row
        for row in published["mappings"]
    ])
    rejected = reconcile_companion(start, amended_final, amended_companion, inventory_path=inventory)
    reopened = reconcile_companion(start, final, companion, inventory_path=inventory)
    assert reopened == published
    _revision10_witness(directory, "logical-slot", files, hashes, native, published=published, reopened=reopened,
                        grafted=rejected, actual_slot=actual_slot, grafted_slot=wrong_slot, attempt_id=attempt_id)
    assert rejected["mappings"] == [row for row in published["mappings"] if row != primary] and rejected["issues"]


def test_pytest_companion_preserves_neutral_filename_for_single_character(tmp_path):
    from evidattice.pytest_scope import reconcile_companion, reconcile_manifests

    directory = tmp_path / "suite"
    *files, native = _revision9_run(directory, _required_primary(_MCP_REQUEST),
                                    controls={"neutral_filename": True, "retry_primary": True},
                                    test_source=_ONE_CHARACTER_CASE)
    inventory, start, final, companion = files
    hashes = _database_hashes(directory)
    manifest, published = _read(final), _read(companion)
    primary_slot, = [entry["slot"] for entry in manifest["collection"] if entry["scenario"] == "mixed.primary"]
    attempts = [row for row in manifest["attempts"] if row["slot"] == primary_slot]
    assert [row["state"] for row in attempts] == ["rerun", "completed"]
    observed_files = [_read(directory / f"capture-on-primary-{i}.observation.json") for i in (1, 2)]
    assert [observation["file"] for observation in observed_files] == ["capture-on-primary-1.sqlite", "capture-on-primary-2.sqlite"]
    reopened = reconcile_companion(start, final, companion, inventory_path=inventory)
    coverage = reconcile_manifests(start, final, inventory_path=inventory)
    assert reopened == published and coverage == manifest["coverage"]
    _revision10_witness(directory, "neutral-filename", files, hashes, native, published=published, reopened=reopened,
                        coverage=coverage, attempt_ids=[row["id"] for row in attempts])
    assert coverage["status"] == "observed"
    assert _requirements(coverage) == {
        "mixed.primary": ("observed", [row["id"] for row in attempts]),
        "mixed.neighbor": ("observed", [_owner_attempt(manifest, "mixed.neighbor")]),
    }
    _assert_primary_references(directory, reopened, observed_files, [row["id"] for row in attempts], ["a"])
    neighbor, = [row for row in reopened["mappings"] if row["owner"]["scenario"] == "mixed.neighbor"]
    assert (neighbor["source"]["path"], neighbor["owner"]["attempt_id"]) == (
        "capture-on-neighbor.sqlite", _owner_attempt(manifest, "mixed.neighbor"),
    )


def test_pytest_companion_rejects_copied_strenum_filename(tmp_path):
    from evidattice.pytest_scope import reconcile_companion

    directory = tmp_path / "suite"
    primary = {**_PRIMARY, "mcp_slots": ["legacy"]}
    *files, native = _revision9_run(directory, primary, controls={"private_filename": True},
                                    test_source=_APPROVED_ENUM_CASE)
    *ordinary, native_ordinary = _revision9_run(directory / "ordinary", primary, controls={"private_filename": True},
                                               test_source=_APPROVED_STRING_CASE)
    assert native == native_ordinary and any("[approved-case]" in row[0] for row in native["phases"])
    inventory, start, final, companion = files
    ordinary_inventory, ordinary_start, ordinary_final, ordinary_companion = ordinary
    hashes = _database_hashes(directory)
    ordinary_hashes = _database_hashes(directory / "ordinary")
    raw_path = _read(directory / "capture-on-primary.observation.json")["file"]
    ordinary_path = _read(directory / "ordinary/capture-on-primary.observation.json")["file"]
    assert raw_path == ordinary_path and _PRIVATE_FILENAME in raw_path.encode()
    assert raw_path in hashes and ordinary_path in ordinary_hashes
    published = _read(companion)
    reopened = reconcile_companion(start, final, companion, inventory_path=inventory)
    ordinary_reopened = reconcile_companion(ordinary_start, ordinary_final, ordinary_companion,
                                           inventory_path=ordinary_inventory)
    plain_enum = directory / "plain-enum"
    *plain_files, native_plain = _revision9_run(plain_enum, primary, controls={"private_filename": True},
                                                test_source=_APPROVED_ENUM_CASE.replace("StrEnum", "Enum"))
    plain_inventory, plain_start, plain_final, plain_companion = plain_files
    assert native_plain == native and _read(plain_start)["collection"] == _read(start)["collection"]
    assert _read(plain_enum / "capture-on-primary.observation.json")["file"] == raw_path
    plain_hashes = _database_hashes(plain_enum)
    assert raw_path in plain_hashes
    plain_reopened = reconcile_companion(plain_start, plain_final, plain_companion, inventory_path=plain_inventory)
    assert _database_hashes(plain_enum) == plain_hashes
    assert all(_PRIVATE_FILENAME not in file.read_bytes() for file in (plain_start, plain_final, plain_companion))
    assert _PRIVATE_FILENAME not in json.dumps(plain_reopened).encode()
    assert {row["owner"]["scenario"] for row in plain_reopened["mappings"]} == {"mixed.neighbor"}
    assert plain_reopened == _read(plain_companion)
    assert reopened == published and ordinary_reopened == _read(ordinary_companion)
    assert _database_hashes(directory / "ordinary") == ordinary_hashes
    assert _read(start)["collection"] == _read(ordinary_start)["collection"]
    _revision10_witness(directory, "enum-filename", files, hashes, native, published=published, reopened=reopened,
                        ordinary_reopened=ordinary_reopened, ordinary_source_hashes=ordinary_hashes,
                        plain_enum_reopened=plain_reopened, plain_enum_source_hashes=plain_hashes)
    assert all(_PRIVATE_FILENAME not in file.read_bytes() for file in (start, final, companion))
    assert _PRIVATE_FILENAME not in json.dumps(reopened).encode()
    assert _PRIVATE_FILENAME not in json.dumps(ordinary_reopened).encode()
    assert {row["owner"]["scenario"] for row in reopened["mappings"]} == {"mixed.neighbor"}
    assert {row["owner"]["scenario"] for row in ordinary_reopened["mappings"]} == {"mixed.neighbor"}


@pytest.mark.parametrize("scheduler", ["serial", "load"])
def test_pytest_companion_distinguishes_fixed_and_copied_filename_parts(tmp_path, scheduler):
    from evidattice.pytest_scope import reconcile_companion, reconcile_manifests

    directory = tmp_path / "suite"
    observations = {}
    cases = (
        ("neutral-value", directory, "im", "approved-case", {}),
        ("neutral-id", directory / "neutral-id", "unrelated-value", "ql", {}),
        ("copied-value", directory / "copied-value", "im", "approved-case", {"private_filename": True}),
        ("copied-id", directory / "copied-id", "unrelated-value", "ql", {"private_filename_id": True}),
    )
    for case, location, value, native_id, options in cases:
        test_source = _APPROVED_STRING_CASE.replace(
            f'"{_PRIVATE_FILENAME.decode()}", id="approved-case"', f'{value!r}, id={native_id!r}',
        )
        *files, native = _revision9_run(
            location, _required_primary(_MCP_REQUEST), scheduler=scheduler,
            controls={"neutral_filename": True, "retry_primary": True, **options}, test_source=test_source,
        )
        inventory, start, final, companion = files
        hashes = _database_hashes(location)
        manifest, published = map(_read, (final, companion))
        primary_slot, = [row["slot"] for row in manifest["collection"] if row["scenario"] == "mixed.primary"]
        attempts = [row for row in manifest["attempts"] if row["slot"] == primary_slot]
        assert [row["state"] for row in attempts] == ["rerun", "completed"]
        native_primary = [row[1:] for row in native["phases"] if row[0].endswith(f"::test_primary[{native_id}]")]
        assert native_primary == [
            ["call", "passed"], ["call", "passed"], ["setup", "passed"], ["setup", "passed"],
            ["teardown", "passed"], ["teardown", "rerun"],
        ]
        filenames = [_read(location / f"capture-on-primary-{i}.observation.json")["file"] for i in (1, 2)]
        reopened = reconcile_companion(start, final, companion, inventory_path=inventory)
        coverage = reconcile_manifests(start, final, inventory_path=inventory)
        assert reopened == published and coverage == manifest["coverage"]
        assert _database_hashes(location) == hashes
        for row in reopened["mappings"]:
            source, owner = row["source"], row["owner"]
            attempt, = [item for item in manifest["attempts"] if item["id"] == owner["attempt_id"]]
            assert owner["suite_run_id"] == _read(start)["manifest_id"]
            assert owner["logical_execution_id"] == attempt["slot"]
            assert source["sha256"] == hashes[source["path"]]
        observations[case] = {
            "native_report": native, "original_body_source_hash": _hash(location / "test_mixed_sources.py"),
            "source_hashes_before": hashes, "source_hashes_after": _database_hashes(location),
            "published": published, "reopened": reopened, "coverage": coverage,
            "attempt_ids": [row["id"] for row in attempts], "neighbor_id": _owner_attempt(manifest, "mixed.neighbor"),
            "filenames": filenames,
        }

    (directory / "revision11-witness.json").write_text(json.dumps({
        "scheduler": scheduler, "cases": observations,
    }, indent=2))
    for kind, copied_part in (("value", "im"), ("id", "ql")):
        neutral, copied = (observations[f"{prefix}-{kind}"] for prefix in ("neutral", "copied"))
        assert neutral["native_report"] == copied["native_report"]
        assert neutral["filenames"] == ["capture-on-primary-1.sqlite", "capture-on-primary-2.sqlite"]
        assert copied["filenames"] == [f"capture-on-primary-{i}--{copied_part}.sqlite" for i in (1, 2)]
        assert _requirements(copied["coverage"]) == {
            "mixed.primary": ("unknown", []), "mixed.neighbor": ("observed", [copied["neighbor_id"]]),
        }
        assert [(row["source"]["path"], row["owner"]["attempt_id"]) for row in copied["reopened"]["mappings"]] == [
            ("capture-on-neighbor.sqlite", copied["neighbor_id"]),
        ]
        for name in copied["filenames"]:
            assert name in copied["source_hashes_before"]
            for document in ("capture-on.sqlite.start.json", "capture-on.sqlite.final.json",
                             "capture-on.sqlite.companion.json"):
                assert name.encode() not in (directory / f"copied-{kind}" / document).read_bytes()
        assert neutral["coverage"]["status"] == "observed"
        assert _requirements(neutral["coverage"]) == {
            "mixed.primary": ("observed", neutral["attempt_ids"]),
            "mixed.neighbor": ("observed", [neutral["neighbor_id"]]),
        }
        neutral_location = directory if kind == "value" else directory / "neutral-id"
        neutral_originals = [_read(neutral_location / f"capture-on-primary-{i}.observation.json") for i in (1, 2)]
        _assert_primary_references(neutral_location, neutral["reopened"], neutral_originals,
                                   neutral["attempt_ids"], [copied_part])
        neighbor, = [row for row in neutral["reopened"]["mappings"] if row["owner"]["scenario"] == "mixed.neighbor"]
        assert (neighbor["source"]["path"], neighbor["owner"]["attempt_id"]) == (
            "capture-on-neighbor.sqlite", neutral["neighbor_id"],
        )


def _assert_primary_references(directory, companion, observations, attempt_ids, private_parts):
    mappings = {item["owner"]["attempt_id"]: item["source"] for item in companion["mappings"]
                if item["owner"]["scenario"] == "mixed.primary"}
    assert set(mappings) == set(attempt_ids)
    for actual, attempt_id in zip(observations, attempt_ids, strict=True):
        source = mappings[attempt_id]
        assert source["path"] != actual["file"]
        assert all(part.casefold() not in source["path"].casefold() for part in private_parts)
        original, published = (directory / name for name in (actual["file"], source["path"]))
        assert source["sha256"] == actual["before"] == actual["after"] == _hash(original) == _hash(published)
        assert source["turn_id"] == actual["turn_ids"][0]
        with closing(sqlite3.connect(published.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            assert db.execute("SELECT run_id, close_state FROM runs").fetchall() == [(source["run_id"], "clean")]
            assert db.execute("SELECT turn_id FROM turns WHERE turn_id=?", (source["turn_id"],)).fetchall() == [
                (actual["turn_ids"][0],),
            ]


def _fresh_companion_readback(directory, files, published):
    from evidattice.pytest_scope import reconcile_companion, reconcile_manifests

    inventory, start, final, companion = files
    portable = directory / "portable-readback"
    portable.mkdir()
    for file in files:
        shutil.copyfile(file, portable / file.name)
    sources = {row["path"] for row in _read(final)["sources"]}
    sources.update(row["source"]["path"] for row in published["mappings"])
    for name in sources:
        shutil.copyfile(directory / name, portable / name)
    coverage = reconcile_manifests(portable / start.name, portable / final.name, inventory_path=portable / inventory.name)
    reopened = reconcile_companion(portable / start.name, portable / final.name, portable / companion.name,
                                   inventory_path=portable / inventory.name)
    return coverage, reopened


@pytest.mark.parametrize("scheduler", ["serial", "load"])
def test_pytest_companion_rewrites_joined_private_filename_text(tmp_path, scheduler):
    from evidattice.pytest_scope import reconcile_companion, reconcile_manifests

    root = tmp_path / "suite"
    ordinary = _APPROVED_STRING_CASE
    custom_id = ordinary.replace('id="approved-case"', 'id="synthetic-private-id"')
    neutral = ordinary.replace('"synthetic-private-param-token", id="approved-case"', '"im", id="ql"')
    cases = (
        ("glued-value", root, ordinary, {"private_filename": True, "glued_filename": True}, [_PRIVATE_FILENAME.decode()]),
        ("separated-value", root / "separated-value", ordinary, {"private_filename": True}, [_PRIVATE_FILENAME.decode()]),
        ("glued-id", root / "glued-id", custom_id, {"private_filename_id": True, "glued_filename": True},
         ["synthetic-private-id"]),
        ("separated-id", root / "separated-id", custom_id, {"private_filename_id": True}, ["synthetic-private-id"]),
        ("glued-enum", root / "glued-enum", _APPROVED_ENUM_CASE, {"private_filename": True, "glued_filename": True},
         [_PRIVATE_FILENAME.decode()]),
        ("neutral", root / "neutral", neutral, {}, ["im", "ql"]),
    )
    results = {}
    for case, directory, body, options, private in cases:
        *files, native = _revision9_run(
            directory, _required_primary(_MCP_REQUEST), scheduler=scheduler,
            controls={"neutral_filename": True, "retry_primary": True, **options}, test_source=body,
        )
        inventory, start, final, companion = files
        hashes = _database_hashes(directory)
        manifest, published = map(_read, (final, companion))
        primary_slot, = [entry["slot"] for entry in manifest["collection"] if entry["scenario"] == "mixed.primary"]
        attempts = [row for row in manifest["attempts"] if row["slot"] == primary_slot]
        assert [row["state"] for row in attempts] == ["rerun", "completed"]
        assert sum(row[1:] == ["teardown", "rerun"] for row in native["phases"]) == 1
        originals = [_read(directory / f"capture-on-primary-{i}.observation.json") for i in (1, 2)]
        filenames = [row["file"] for row in originals]
        actual_names = {
            "neutral": [f"capture-on-primary-{i}.sqlite" for i in (1, 2)],
            "glued": [f"capture-on-primary{private[0]}{i}.sqlite" for i in (1, 2)],
            "separated": [f"capture-on-primary-{i}--{private[0]}.sqlite" for i in (1, 2)],
        }
        assert filenames == actual_names[case.split("-", 1)[0]]
        reopened = reconcile_companion(start, final, companion, inventory_path=inventory)
        coverage = reconcile_manifests(start, final, inventory_path=inventory)
        fresh_coverage, fresh_companion = _fresh_companion_readback(directory, files, published)
        assert reopened == published == fresh_companion
        assert coverage == manifest["coverage"] == fresh_coverage
        assert _database_hashes(directory) == hashes
        results[case] = {
            "native_report": native, "original_body_source_hash": _hash(directory / "test_mixed_sources.py"),
            "source_hashes_before": hashes, "source_hashes_after": _database_hashes(directory),
            "published": published, "reopened": reopened, "coverage": coverage,
            "fresh_coverage": fresh_coverage, "fresh_companion": fresh_companion,
            "attempt_ids": [row["id"] for row in attempts], "neighbor_id": _owner_attempt(manifest, "mixed.neighbor"),
            "filenames": filenames, "private_text": private,
        }

    (root / "revision12-witness.json").write_text(json.dumps({"scheduler": scheduler, "cases": results}, indent=2))
    assert results["glued-value"]["native_report"] == results["separated-value"]["native_report"]
    assert results["glued-value"]["native_report"] == results["glued-enum"]["native_report"]
    assert results["glued-id"]["native_report"] == results["separated-id"]["native_report"]
    for case, directory, _, _, private in cases:
        row = results[case]
        neighbor_id = row["neighbor_id"]
        neighbor, = [item for item in row["published"]["mappings"] if item["owner"]["scenario"] == "mixed.neighbor"]
        assert neighbor["owner"]["attempt_id"] == neighbor_id
        for document in ("capture-on.sqlite.start.json", "capture-on.sqlite.final.json", "capture-on.sqlite.companion.json"):
            assert all(name.encode() not in (directory / document).read_bytes() for name in row["filenames"])
        if case.startswith("separated-"):
            assert row["published"]["mappings"] == [neighbor]
            assert _requirements(row["coverage"]) == {
                "mixed.primary": ("unknown", []), "mixed.neighbor": ("observed", [neighbor_id]),
            }
        else:
            originals = [_read(directory / f"capture-on-primary-{i}.observation.json") for i in (1, 2)]
            _assert_primary_references(directory, row["published"], originals, row["attempt_ids"], private)
            assert row["coverage"]["status"] == "observed"
            assert _requirements(row["coverage"]) == {
                "mixed.primary": ("observed", row["attempt_ids"]), "mixed.neighbor": ("observed", [neighbor_id]),
            }
