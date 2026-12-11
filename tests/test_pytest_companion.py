"""Exercise a real SDK workload and a portable mixed-source pytest companion."""

from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import json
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


def pytest_runtest_logreport(report):
    _reports.append([report.nodeid, report.when, report.outcome])


@pytest.fixture
def echo(request):
    global _PREVIOUS
    mode = request.node.originalname.removeprefix("test_")
    path = Path(f"{_STEM}-{mode}.sqlite").resolve()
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
                evidence = OperationEvidence()
                result = await adapter.call_tool("echo", {"text": text}, evidence=evidence)
                assert evidence.start.status == evidence.terminal.status == "accepted"
                assert evidence.start.turn_id == evidence.terminal.turn_id == turn_ids[-1]
                operations.append(["result", result.content[0].text])
        operations.append(["client", "exited"])
        return result.content[0].text

    def invoke(text):
        return asyncio.run(asyncio.wait_for(call(text, "legacy"), 10))

    yield invoke
    assert len(authorizations) == 1
    authorization = authorizations[0]
    live = capture_scope() is not None
    assert (authorization is not None) == live
    assert asyncio.run(asyncio.wait_for(call("other-turn", "undeclared"), 10)) == "other-turn"
    assert authorizations[1] is None
    assert bind_mcp_turn(path, authorization=authorization) is None  # still open
    closed = rec.close(timeout=3)
    assert closed.writer_stopped and closed.portable
    before = sha256(path.read_bytes()).hexdigest()
    if live:
        prior_capture_file = Path(f"capture-off-{mode}.sqlite").resolve()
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
    assert bool(valid) == live
    replay = bind_mcp_turn(path, authorization=authorization)
    assert replay is None or replay == valid
    _PREVIOUS = path, authorization
    after = sha256(path.read_bytes()).hexdigest()
    assert before == after
    Path(f"{_STEM}-{mode}.observation.json").write_text(json.dumps({
        "native": operations, "file": path.name, "turn_ids": turn_ids,
        "before": before, "after": after, "bound": valid,
        "invalid_rejected": live, "replay_bound": replay is not None,
    }, indent=2))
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
