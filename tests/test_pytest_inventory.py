"""Exercise the controller's independently supplied inventory against portable evidence."""

import json

from evidattice._pytest_inventory import InventoryManifest


def _write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_pytest_inventory_keeps_uncollected_required_execution_visible(tmp_path):
    inventory = _write(tmp_path / "required.json", {"schema": 1, "required": [
        {"scenario": "missing", "version": "1", "variant": {}, "min_attempts": 1,
         "sources": [{"slot": "attempt", "profile": "pytest"}]},
    ]})
    manifest = InventoryManifest(inventory, tmp_path / "recording.sqlite", build_id="synthetic", scheduler="serial")
    manifest.write_start(collection=[], deselected=[], expected_workers=[], collection_status="reconciled")
    start = json.loads(manifest.start_path.read_text())
    assert start["inventory"]["required"][0]["scenario"] == "missing"

    manifest.write_final(collection=[], deselected=[], workers=[], attempts=[], sources=[],
                         session_exit=0, collection_status="reconciled", attribution="verified")
    final = json.loads(manifest.final_path.read_text())
    assert final["complete"] is True
    required = final["coverage"]["requirements"]
    assert [(row["scenario"], row["status"]) for row in required] == [("missing", "unknown")]


def test_pytest_inventory_reopens_receipts_and_keeps_neighbor_coverage(tmp_path):
    import os
    from pathlib import Path
    import subprocess
    import sys

    from evidattice._pytest_inventory import reconcile_manifests, snapshot_source
    from evidattice.behavior import BehaviorRecorder

    recorder = tmp_path / "recording.sqlite"
    start = Path(f"{recorder}.start.json")
    final = Path(f"{recorder}.final.json")
    observation = {"source_id": "fixture", "kind": "fixture.received"}
    attempt = {"slot": "attempt", "profile": "pytest", "observations": [observation]}
    upload = {"slot": "sidecar", "profile": "pytest", "observations": [observation]}
    inventory = _write(tmp_path / "required.json", {"schema": 1,
        "required": [
            {"scenario": "healthy", "sources": [attempt]},
            {"scenario": "awaiting-upload", "sources": [attempt, upload]},
            {"scenario": "not-applicable", "allow_na": ["skipped"]},
            {"scenario": "unapproved-skip"},
            {"scenario": "filtered"},
        ],
        "late_sources": [{"slot": "sidecar", "profile": "pytest"}],
    })
    (tmp_path / "test_example.py").write_text(
        """
import json
import os
from pathlib import Path

import pytest
from evidattice.pytest_scope import current_scenario


def _record():
    current_scenario().business_event("fixture.received", source_id="fixture",
                                      source_event_id="occurrence", component="fixture")


@pytest.mark.evidattice(scenario="healthy")
def test_healthy():
    start = Path(os.environ["INVENTORY_START"])
    report = json.loads(start.read_text())
    assert not Path(os.environ["INVENTORY_FINAL"]).exists()
    assert report["collection_status"] == "reconciled"
    assert report["collection"][0]["scenario"] == "healthy"
    assert report["deselected"][0]["scenario"] == "filtered"
    assert len(report["inventory"]["required"]) == 5
    _record()


@pytest.mark.evidattice(scenario="awaiting-upload")
def test_late():
    _record()


@pytest.mark.evidattice(scenario="not-applicable")
@pytest.mark.skip(reason="synthetic reason that is not retained")
def test_known_skip():
    raise AssertionError


@pytest.mark.evidattice(scenario="unapproved-skip")
def test_unapproved_skip():
    pytest.skip("synthetic reason that is not retained")


@pytest.mark.evidattice(scenario="filtered")
def test_filtered():
    raise AssertionError
""",
        encoding="utf-8",
    )
    environment = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                   "INVENTORY_START": str(start), "INVENTORY_FINAL": str(final)}
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        environment.pop(name, None)
    completed = subprocess.run(
        [sys.executable, "-IB", "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "-p", "evidattice.pytest_scope", "--evidattice-recording", str(recorder),
         "--evidattice-build", "inventory-fixture", "--evidattice-inventory", str(inventory),
         "-k", "not filtered", "test_example.py"],
        env=environment, cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "2 passed, 2 skipped, 1 deselected" in completed.stdout
    written = json.loads(final.read_text())
    assert written["complete"] is True
    assert written["session_exit"] == 0
    assert "synthetic reason" not in start.read_text() + final.read_text()

    def statuses(result):
        return {row["scenario"]: row["status"] for row in result["requirements"]}

    expected = {
        "healthy": "observed", "awaiting-upload": "unknown", "not-applicable": "na",
        "unapproved-skip": "unknown", "filtered": "unknown",
    }
    assert statuses(written["coverage"]) == expected
    assert statuses(reconcile_manifests(start, final, inventory_path=inventory)) == expected

    def receipt(name, *, scenario="awaiting-upload"):
        path = tmp_path / f"{name}.sqlite"
        with BehaviorRecorder(path, build_id="inventory-fixture") as sidecar:
            with sidecar.scenario(scenario) as execution:
                execution.business_event(observation["kind"], source_id=observation["source_id"],
                                         source_event_id="portable-observation", component="fixture")
        source = snapshot_source(path, slot="sidecar")
        return _write(tmp_path / f"{name}.json", {"schema": 1, "kind": "pytest-source-receipt",
                      "manifest_id": written["manifest_id"], "sources": [source]})

    wrong = receipt("wrong-scope", scenario="healthy")
    absent = reconcile_manifests(start, final, receipt_paths=[wrong])
    assert statuses(absent) == expected
    assert next(row for row in absent["sources"] if row["slot"] == "sidecar")["status"] == "available"

    first = receipt("late")
    recording_bytes = recorder.read_bytes()
    delivered = reconcile_manifests(start, final, inventory_path=inventory, receipt_paths=[first])
    assert recorder.read_bytes() == recording_bytes
    assert statuses(delivered) == {**expected, "awaiting-upload": "observed"}
    assert next(row for row in delivered["sources"] if row["slot"] == "sidecar")["delivery"] == "late"
    second = receipt("conflict")
    conflict = reconcile_manifests(start, final, receipt_paths=[first, second])
    assert statuses(conflict) == expected
    assert next(row for row in conflict["sources"] if row["slot"] == "sidecar")["status"] == "conflicting"

    (tmp_path / "late.sqlite").write_bytes(b"synthetic damaged recording")
    damaged = reconcile_manifests(start, final, receipt_paths=[first])
    assert statuses(damaged) == expected
    assert next(row for row in damaged["sources"] if row["slot"] == "sidecar")["status"] == "damaged"

    truncated = tmp_path / "truncated.json"
    truncated.write_text("{", encoding="utf-8")
    for begin, end in ((start, truncated), (truncated, final)):
        incomplete = reconcile_manifests(begin, end, inventory_path=inventory)
        assert statuses(incomplete) == dict.fromkeys(expected, "unknown")
