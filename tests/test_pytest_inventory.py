"""Exercise the controller's independently supplied inventory against portable evidence."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from evidattice._pytest_inventory import InventoryManifest, reconcile_manifests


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


@pytest.mark.parametrize("scheduler", ["serial", "load"])
def test_pytest_inventory_requires_matching_skip_condition(tmp_path, monkeypatch, scheduler):
    from tests.test_pytest_distributed import _CONTROLLER_REPORTS
    from tests.test_pytest_scope import _portable_read, _run_pytest, _source_hashes, _suite

    from evidattice.pytest_scope import reconcile_manifests

    directory = tmp_path / "suite"
    _suite(directory, {"test_skip.py": """
        import os

        import pytest

        from evidattice.pytest_scope import current_scenario, skip_condition


        @pytest.mark.evidattice(scenario="conditional.case")
        def test_same_case():
            condition = os.environ["EVIDATTICE_FIXTURE_SKIP_KIND"]
            if condition == "untagged":
                pytest.skip("synthetic private reason")
            if condition == "unavailable" and (scenario := current_scenario()) is not None:
                scenario.business_event("pytest.skip.condition.call.maintenance", source_id="pytest",
                                        source_event_id="unrelated-app-event", component="pytest")
            with skip_condition(condition):
                pytest.skip("synthetic private reason")


        @pytest.mark.evidattice(scenario="healthy.neighbor")
        def test_healthy_neighbor():
            assert True


        @pytest.mark.evidattice(scenario="legacy.blanket")
        @pytest.mark.skip(reason="synthetic static private reason")
        def test_legacy_blanket():
            raise AssertionError("the native skip marker did not run")
    """}, _CONTROLLER_REPORTS)
    inventory = _write(directory / "required.json", {"schema": 1, "required": [
        {"scenario": "conditional.case", "allow_na": [{"outcome": "skipped", "condition": "maintenance"}]},
        {"scenario": "healthy.neighbor"},
        {"scenario": "legacy.blanket", "allow_na": ["skipped"]},
    ]})
    common = ("-p", "xdist", "-n", "1", "--dist=load") if scheduler == "load" else ()
    original = _source_hashes(directory)
    for condition in ("maintenance", "unavailable", "untagged"):
        monkeypatch.setenv("EVIDATTICE_FIXTURE_SKIP_KIND", condition)
        off, native, _ = _run_pytest(directory, f"{condition}-off", options=(*common, "-rs"))
        on, captured, base = _run_pytest(
            directory, f"{condition}-on", build=condition, options=(*common, "-rs", f"--evidattice-inventory={inventory}"),
        )
        assert (off.returncode, on.returncode, captured) == (0, 0, native)
        assert ["test_skip.py::test_same_case", "call", "skipped"] in native["phases"]
        assert "synthetic private reason" in off.stdout and "synthetic private reason" in on.stdout
        assert _source_hashes(directory) == original
        start, final = (base.with_suffix(f".sqlite.{side}.json") for side in ("start", "final"))
        published = json.loads(final.read_text())
        reconciled = reconcile_manifests(start, final, inventory_path=inventory)
        assert reconciled == published["coverage"]
        expected = "na" if condition == "maintenance" else "unknown"
        assert [(row["scenario"], row["status"]) for row in reconciled["requirements"]] == [
            ("conditional.case", expected), ("healthy.neighbor", "observed"), ("legacy.blanket", "na"),
        ]
        assert reconciled["status"] == ("observed" if condition == "maintenance" else "unknown")

        source, = published["sources"]
        recording = directory / source["path"]
        for file in (start, final, recording):
            assert b"private reason" not in file.read_bytes()
        attempt = next(row for row in published["attempts"] if row["slot"] == "test:1")
        with _portable_read(recording, tmp_path / f"{condition}-readback") as reader:
            actual = reader.execute(
                "SELECT execution_id, kind, witness_class FROM events "
                "WHERE source_id='pytest' AND kind LIKE 'pytest.skip.condition.%' ORDER BY rowid"
            ).fetchall()
            expected_events = []
            if condition == "unavailable":
                expected_events.append((attempt["execution_id"], "pytest.skip.condition.call.maintenance", "app_reported"))
            if condition != "untagged":
                expected_events.append((attempt["execution_id"], f"pytest.skip.condition.call.{condition}", "test_reported"))
            assert actual == expected_events
        skipped = next(report for report in attempt["reports"] if report["outcome"] == "skipped")
        if condition == "maintenance":
            # A portable event alone does not substitute for the missing native report association.
            assert skipped.pop("skip_condition") == condition
        elif condition == "unavailable":
            # A relabeled manifest report cannot substitute for the actual portable witness.
            assert skipped["skip_condition"] == condition
            skipped["skip_condition"] = "maintenance"
        else:
            assert "skip_condition" not in skipped
        unverified = _write(directory / f"{condition}-unverified.final.json", published)
        assert reconcile_manifests(start, unverified, inventory_path=inventory)["requirements"][0]["status"] == "unknown"


def test_pytest_inventory_reopens_receipts_and_keeps_neighbor_coverage(tmp_path):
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
from evidattice.behavior import BehaviorRecorder
from evidattice.pytest_scope import bind_source, current_scenario, snapshot_source


def _record():
    current_scenario().business_event("fixture.received", source_id="fixture",
                                      source_event_id="occurrence", component="fixture")


def _prepare_side(name, scenario):
    path = Path(f"{name}.sqlite")
    with BehaviorRecorder(path, build_id="inventory-fixture") as sidecar:
        with sidecar.scenario(scenario) as execution:
            execution.business_event("fixture.received", source_id="fixture",
                                     source_event_id="portable-observation", component="fixture")
            execution_id = execution.execution_id
    bound = bind_source(path, slot="sidecar", execution_id=execution_id)
    assert (bound is None) == (name == "wrong-scope")
    source = bound if bound is not None else snapshot_source(path, slot="sidecar", execution_id=execution_id)
    path.with_suffix(".descriptor.json").write_text(json.dumps(source))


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
    _prepare_side("wrong-scope", "healthy")


@pytest.mark.evidattice(scenario="awaiting-upload")
def test_late():
    _record()
    _prepare_side("late", "awaiting-upload")
    _prepare_side("conflict", "awaiting-upload")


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

    def receipt(name):
        source = json.loads((tmp_path / f"{name}.descriptor.json").read_text())
        return _write(tmp_path / f"{name}.json", {"schema": 1, "kind": "pytest-source-receipt",
                      "manifest_id": written["manifest_id"], "sources": [source]})

    wrong = receipt("wrong-scope")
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


@pytest.mark.parametrize(
    ("local_name", "repeat_binding"),
    [("retry-owner", False), ("worker-local", False), ("worker-local", True)],
)
def test_side_recording_credits_only_its_witnessed_attempt(tmp_path, local_name, repeat_binding):
    inventory = tmp_path / "required.json"
    observation = {"source_id": "worker", "kind": "worker.done"}
    _write(inventory, {"schema": 1, "required": [
        {"scenario": "retry-owner", "min_attempts": 2, "sources": [
            {"slot": "sidecar", "profile": "pytest", "observations": [observation]},
        ]},
        {"scenario": "healthy-neighbor"},
    ], "late_sources": [{"slot": "sidecar", "profile": "pytest"}]})
    suite = tmp_path / "test_retry.py"
    suite.write_text("""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
import os
from pathlib import Path

import pytest

from evidattice.behavior import BehaviorRecorder
from evidattice import pytest_scope

calls = 0
recording = Path(os.environ["SIDE_RECORDING"])
descriptor = recording.with_suffix(".json")


def record_side(owner):
    with pytest_scope.bind_scope(owner):
        with BehaviorRecorder(recording, build_id="side-fixture") as side:
            with side.scenario(os.environ["SIDE_SCENARIO"]) as execution:
                execution.business_event("worker.done", source_id="worker",
                                         source_event_id="once", component="fixture")
                execution_id = execution.execution_id
            with side.scenario(os.environ["SIDE_SCENARIO"]) as decoy:
                decoy.business_event("worker.done", source_id="worker",
                                     source_event_id="decoy", component="fixture")
                decoy_id = decoy.execution_id
        bind_source(owner, execution_id)
        recording.with_suffix(".decoy").write_text(decoy_id)


def bind_source(owner, execution_id):
    with pytest_scope.bind_scope(owner):
        if hasattr(pytest_scope, "bind_source"):
            result = pytest_scope.bind_source(recording, slot="sidecar", execution_id=execution_id)
        else:  # Express the baseline's file-only receipt before the ownership API exists.
            result = None
        if result is None:
            result = {**pytest_scope.snapshot_source(recording, slot="sidecar"), "execution_id": execution_id}
        descriptor.write_text(json.dumps(result))


@pytest.mark.evidattice(scenario="retry-owner")
@pytest.mark.flaky(reruns=1)
def test_owner():
    global calls
    calls += 1
    owner = pytest_scope.capture_scope()
    if calls == 1:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(copy_context().run, record_side, owner).result()
        assert False, "synthetic initial failure"
    elif os.environ["SIDE_REPEAT"] == "yes":
        bind_source(owner, json.loads(descriptor.read_text())["execution_id"])


@pytest.mark.evidattice(scenario="healthy-neighbor")
def test_neighbor():
    assert True
""", encoding="utf-8")
    (tmp_path / "conftest.py").write_text("""
import json
import os
from pathlib import Path

reports = []


def pytest_runtest_logreport(report):
    reports.append([report.nodeid, report.when, report.outcome])


def pytest_sessionfinish(session, exitstatus):
    Path(os.environ["NATIVE"]).write_text(json.dumps({"exit": int(exitstatus), "reports": reports}))
""", encoding="utf-8")

    common = [sys.executable, "-IB", "-m", "pytest", "-q", "-p", "no:cacheprovider",
              "-p", "pytest_rerunfailures", "--rootdir", str(tmp_path), str(suite)]
    capture = tmp_path / "with.sqlite"
    safe_native = []
    for name, options in (("without", ()), ("with", ("-p", "evidattice.pytest_scope",
                          f"--evidattice-recording={capture}", f"--evidattice-inventory={inventory}"))):
        environment = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                       "SIDE_SCENARIO": local_name, "SIDE_REPEAT": "yes" if repeat_binding else "no",
                       "NATIVE": str(tmp_path / f"native-{name}.json"),
                       "SIDE_RECORDING": str(tmp_path / f"side-{name}.sqlite")}
        for var in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
            environment.pop(var, None)
        command = [*common, *options]
        completed = subprocess.run(command, env=environment, cwd=tmp_path, text=True,
                                   capture_output=True, timeout=30)
        (tmp_path / f"native-{name}.log").write_text(
            f"Command: {command!r}\nExit: {completed.returncode}\n" + completed.stdout + completed.stderr,
            encoding="utf-8",
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        safe_native.append(json.loads((tmp_path / f"native-{name}.json").read_text()))
    assert safe_native[0] == safe_native[1]
    assert ["test_retry.py::test_owner", "call", "rerun"] in safe_native[0]["reports"]

    start = capture.with_suffix(".sqlite.start.json")
    final = capture.with_suffix(".sqlite.final.json")
    document = json.loads(final.read_text())
    assert [attempt["state"] for attempt in document["attempts"]] == ["rerun", "completed", "completed"]
    first, second, neighbor = [attempt["id"] for attempt in document["attempts"]]
    assert len({first, second, neighbor}) == 3
    descriptor = json.loads((tmp_path / "side-with.json").read_text())

    def receipt(name, source):
        manifest = _write(tmp_path / f"{name}.json", {"schema": 1, "kind": "pytest-source-receipt",
                          "manifest_id": document["manifest_id"], "sources": [source]})
        output = reconcile_manifests(start, final, inventory_path=inventory, receipt_paths=[manifest])
        return {row["scenario"]: row for row in output["requirements"]}

    rows = receipt("bound", descriptor)
    assert rows["healthy-neighbor"]["status"] == "observed"
    assert rows["healthy-neighbor"]["attempts"] == [neighbor]
    assert rows["retry-owner"]["attempts"] == ([] if repeat_binding else [first])
    assert rows["retry-owner"]["status"] == "unknown"
    assert second not in rows["retry-owner"]["attempts"]
    with closing(sqlite3.connect(capture.as_uri() + "?mode=ro&immutable=1", uri=True)) as native:
        witnessed_executions = {row[0] for row in native.execute(
            "SELECT execution_id FROM events WHERE source_id='pytest' AND kind='pytest.source.bound'"
        )}
    witnessed_owners = [attempt["id"] for attempt in document["attempts"]
                        if attempt["execution_id"] in witnessed_executions]
    assert witnessed_owners == ([first, second] if repeat_binding else [first])
    _write(tmp_path / "ownership-readback.json", {
        "retry_native_attempts": [first, second],
        "side_witnessed_owners": witnessed_owners,
        "side_credited_owners": rows["retry-owner"]["attempts"],
        "healthy_neighbor_attempts": rows["healthy-neighbor"]["attempts"],
        "side_recording": descriptor,
    })

    for name, source in (
        ("unbound", {key: value for key, value in descriptor.items() if key != "execution_id"}),
        ("decoy", {**descriptor, "execution_id": (tmp_path / "side-with.decoy").read_text()}),
    ):
        rows = receipt(name, source)
        assert rows["retry-owner"]["status"] == "unknown" and rows["retry-owner"]["attempts"] == []
        assert rows["healthy-neighbor"]["attempts"] == [neighbor]


@pytest.mark.parametrize("scheduler", ["serial", "load"])
def test_pytest_inventory_assesses_executed_call_with_teardown_skip(tmp_path, monkeypatch, scheduler):
    from tests.test_pytest_distributed import _CONTROLLER_REPORTS
    from tests.test_pytest_scope import _portable_read, _run_pytest, _source_hashes, _suite

    directory = tmp_path / "suite"
    _suite(directory, {"test_phases.py": """
        import os

        import pytest

        from evidattice.pytest_scope import current_scenario, skip_condition


        @pytest.fixture
        def skip_teardown(request):
            yield
            condition = "cleanup" if request.node.name == "test_genuine_skip" else "maintenance"
            with skip_condition(condition):
                pytest.skip("synthetic private teardown reason")


        @pytest.mark.evidattice(scenario="mixed.call")
        def test_mixed_call(skip_teardown):
            case = os.environ["EVIDATTICE_FIXTURE_MIXED_PHASES"]
            scenario = current_scenario()
            if case.endswith("-recorded") and scenario is not None:
                scenario.business_event("fixture.required", source_id="fixture",
                                        source_event_id="required-occurrence", component="fixture")
            assert not case.startswith("fail-"), "synthetic native call failure"


        @pytest.mark.evidattice(scenario="genuine.skip")
        def test_genuine_skip(skip_teardown):
            with skip_condition("maintenance"):
                pytest.skip("synthetic private call reason")
    """}, _CONTROLLER_REPORTS)
    allowed = [{"outcome": "skipped", "condition": "maintenance"}]
    sources = [{"slot": "attempt", "profile": "pytest",
                "observations": [{"source_id": "fixture", "kind": "fixture.required"}]}]
    inventory = _write(directory / "required.json", {"schema": 1, "required": [
        {"scenario": scenario, "allow_na": allowed, "sources": sources}
        for scenario in ("mixed.call", "genuine.skip")
    ]})
    common = ("-p", "xdist", "-n", "1", "--dist=load") if scheduler == "load" else ()
    original = _source_hashes(directory)
    findings = {}
    for call in ("passed", "failed"):
        for recorded in (False, True):
            case = f"{call[:4]}-{'recorded' if recorded else 'missing'}"
            monkeypatch.setenv("EVIDATTICE_FIXTURE_MIXED_PHASES", case)
            off, native, _ = _run_pytest(directory, f"{case}-off", options=common)
            on, captured, base = _run_pytest(
                directory, f"{case}-on", build=case, options=(*common, f"--evidattice-inventory={inventory}"),
            )
            assert (off.returncode, on.returncode, captured) == (int(call == "failed"), int(call == "failed"), native)
            assert ["test_phases.py::test_mixed_call", "call", call] in native["phases"]
            assert ["test_phases.py::test_mixed_call", "teardown", "skipped"] in native["phases"]
            assert ["test_phases.py::test_genuine_skip", "call", "skipped"] in native["phases"]
            assert _source_hashes(directory) == original

            start, final = (base.with_suffix(f".sqlite.{part}.json") for part in ("start", "final"))
            published = json.loads(final.read_text())
            reopened = reconcile_manifests(start, final, inventory_path=inventory)
            assert reopened == published["coverage"]
            mixed = next(attempt for attempt in published["attempts"] if attempt["slot"] == "test:1")
            genuine = next(attempt for attempt in published["attempts"] if attempt["slot"] == "test:2")
            assert {(row["phase"], row["initial_outcome"], row["outcome"]) for row in mixed["reports"]} == {
                ("setup", "passed", "passed"), ("call", call, call), ("teardown", "skipped", "skipped"),
            }
            source, = published["sources"]
            recording = directory / source["path"]
            with _portable_read(recording, tmp_path / f"{case}-readback") as reader:
                events = {
                    (source_id, kind) for source_id, kind in reader.execute(
                        "SELECT source_id, kind FROM events WHERE run_id=? AND execution_id=?",
                        (source["run_id"], mixed["execution_id"]),
                    )
                }
                assert (("fixture", "fixture.required") in events) is recorded
                assert {("pytest", f"pytest.call.{call}"), ("pytest", "pytest.teardown.skipped")} <= events
            assert all(b"private teardown reason" not in path.read_bytes() for path in (start, final, recording))

            by_scenario = {row["scenario"]: row for row in reopened["requirements"]}
            findings[case] = {
                "native_exit": off.returncode,
                "call": call,
                "teardown": "skipped",
                "attempt": mixed["id"],
                "execution_id": mixed["execution_id"],
                "source_run_id": source["run_id"],
                "source": source["path"],
                "recorded_required_event": ("fixture", "fixture.required") in events,
                "mixed_state": mixed["state"],
                "mixed_coverage": by_scenario["mixed.call"]["status"],
                "credited_attempts": by_scenario["mixed.call"]["attempts"],
                "genuine_state": genuine["state"],
                "genuine_coverage": by_scenario["genuine.skip"]["status"],
                "suite_coverage": reopened["status"],
            }
    _write(directory / "mixed-phase-readback.json", findings)
    assert {
        key: (row["mixed_state"], row["mixed_coverage"], row["credited_attempts"], row["genuine_state"],
              row["genuine_coverage"], row["suite_coverage"])
        for key, row in findings.items()
    } == {
        key: ("completed", "observed", [row["attempt"]], "skipped", "na", "observed")
        if key.endswith("-recorded") else ("completed", "unknown", [], "skipped", "na", "unknown")
        for key, row in findings.items()
    }


@pytest.mark.parametrize("scheduler", ["serial", "load"])
def test_pytest_inventory_counts_qualifying_calls_on_teardown_retry(tmp_path, scheduler):
    from tests.test_pytest_distributed import _CONTROLLER_REPORTS
    from tests.test_pytest_scope import _portable_read, _run_pytest, _source_hashes, _suite

    directory = tmp_path / "suite"
    _suite(directory, {"test_teardown_retry.py": """
        import pytest

        from evidattice.pytest_scope import skip_condition


        @pytest.fixture
        def retry(request):
            execution = request.node.execution_count
            yield execution
            if execution == 1:
                pytest.fail("synthetic native teardown failure")


        @pytest.mark.evidattice(scenario="retry.two-skips")
        def test_two_skips(retry):
            pytest.skip("synthetic private skip reason")


        @pytest.mark.evidattice(scenario="retry.replacement-only")
        def test_replacement_only(retry):
            if retry == 1:
                pytest.skip("synthetic private skip reason")


        @pytest.mark.evidattice(scenario="retry.two-calls")
        def test_two_calls(retry):
            assert retry in (1, 2)


        @pytest.mark.evidattice(scenario="retry.allowed-skips")
        def test_allowed_skips(retry):
            with skip_condition("maintenance"):
                pytest.skip("synthetic private skip reason")


        @pytest.mark.evidattice(scenario="healthy.neighbor")
        def test_healthy_neighbor():
            assert True
    """}, _CONTROLLER_REPORTS)
    inventory = _write(directory / "required.json", {"schema": 1, "required": [
        {"scenario": "retry.two-skips", "min_attempts": 1},
        {"scenario": "retry.replacement-only", "min_attempts": 2},
        {"scenario": "retry.two-calls", "min_attempts": 2},
        {"scenario": "retry.allowed-skips", "min_attempts": 1,
         "allow_na": [{"outcome": "skipped", "condition": "maintenance"}]},
        {"scenario": "healthy.neighbor"},
    ]})
    distributed = ("-p", "xdist", "-n", "1", "--dist=load") if scheduler == "load" else ()
    common = (*distributed, "-p", "pytest_rerunfailures", "--reruns", "1")
    original = _source_hashes(directory)
    off, native, _ = _run_pytest(directory, "off", options=common)
    on, captured, base = _run_pytest(
        directory, "on", build="teardown-retry", options=(*common, f"--evidattice-inventory={inventory}"),
    )
    assert (off.returncode, on.returncode, captured) == (0, 0, native)
    assert _source_hashes(directory) == original

    start, final = (base.with_suffix(f".sqlite.{part}.json") for part in ("start", "final"))
    published = json.loads(final.read_text())
    assert published["session_exit"] == 0
    reopened = reconcile_manifests(start, final, inventory_path=inventory)
    assert reopened == published["coverage"]
    requirements = {row["scenario"]: row for row in reopened["requirements"]}
    slots = {row["scenario"]: row["slot"] for row in published["collection"]}
    attempts = {
        scenario: [attempt for attempt in published["attempts"] if attempt["slot"] == slot]
        for scenario, slot in slots.items()
    }
    assert set(attempts) == set(requirements)
    assert len({row["id"] for row in published["attempts"]}) == len(published["attempts"]) == 9
    assert len({row["execution_id"] for row in published["attempts"]}) == 9

    source, = published["sources"]
    recording = directory / source["path"]
    assert all(b"private skip reason" not in path.read_bytes() for path in (start, final, recording))
    cases = (
        ("retry.two-skips", "two_skips", ("skipped", "skipped"), "unknown", ()),
        ("retry.replacement-only", "replacement_only", ("skipped", "passed"), "unknown", (1,)),
        ("retry.two-calls", "two_calls", ("passed", "passed"), "observed", (0, 1)),
        ("retry.allowed-skips", "allowed_skips", ("skipped", "skipped"), "na", ()),
    )
    expected_coverage = {}
    findings = {}
    with _portable_read(recording, tmp_path / "readback") as reader:
        for scenario, test, calls, status, credited in cases:
            physical = attempts[scenario]
            assert [row["state"] for row in physical] == [
                "rerun", "skipped" if calls[1] == "skipped" else "completed",
            ]
            expected_native = []
            observations = []
            for index, (attempt, call) in enumerate(zip(physical, calls, strict=True)):
                teardown = "rerun" if index == 0 else "passed"
                assert [(row["phase"], row["initial_outcome"], row["outcome"]) for row in attempt["reports"]] == [
                    ("setup", "passed", "passed"), ("call", call, call),
                    ("teardown", "failed" if index == 0 else "passed", teardown),
                ]
                node = f"test_teardown_retry.py::test_{test}"
                expected_native.extend([[node, "setup", "passed"], [node, "call", call], [node, "teardown", teardown]])
                rows = reader.execute(
                    "SELECT source_id, kind FROM events WHERE run_id=? AND execution_id=? ORDER BY rowid",
                    (source["run_id"], attempt["execution_id"]),
                ).fetchall()
                required_events = {("pytest", "pytest.setup.passed"), ("pytest", f"pytest.call.{call}"),
                                   ("pytest", f"pytest.teardown.{teardown}")}
                if index == 0:
                    required_events.add(("pytest", "pytest.teardown.failed"))
                if scenario == "retry.allowed-skips":
                    required_events.add(("pytest", "pytest.skip.condition.call.maintenance"))
                assert required_events <= set(rows)
                observations.append(rows)
            assert sorted(expected_native) == [row for row in native["phases"] if row[0] == node]
            expected_coverage[scenario] = (status, [physical[index]["id"] for index in credited])
            findings[scenario] = {
                "physical_attempts": physical,
                "actual_event_rows": observations,
                "published_requirement": requirements[scenario],
            }

    neighbor, = attempts["healthy.neighbor"]
    expected_coverage["healthy.neighbor"] = ("observed", [neighbor["id"]])
    findings["healthy.neighbor"] = {
        "physical_attempts": [neighbor],
        "published_requirement": requirements["healthy.neighbor"],
    }
    _write(directory / "teardown-retry-readback.json", {
        "native": native, "portable_source": source, "cases": findings, "suite_coverage": reopened["status"],
    })
    assert {name: (row["status"], row["attempts"]) for name, row in requirements.items()} == expected_coverage
    assert reopened["status"] == "unknown"
