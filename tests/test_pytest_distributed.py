"""Compare native xdist outcomes and read back independent process evidence."""

from hashlib import sha256
import json

import pytest

from evidattice.pytest_scope import reconcile_manifests

from tests.test_pytest_attempts import _inventory
from tests.test_pytest_scope import _portable_read, _run_pytest, _source_hashes, _suite


_CONTROLLER_REPORTS = '''
def pytest_sessionfinish(session, exitstatus):
    if not hasattr(session.config, "workerinput"):
        path = Path(os.environ["PYTEST_SCOPE_FIXTURE_REPORT"])
        path.write_text(json.dumps({"exit": int(exitstatus), "phases": sorted(_reports)}), encoding="utf-8")
'''


_HEALTHY_SUITE = '''
import json
import os
from pathlib import Path
import pytest

@pytest.mark.evidattice(scenario="synthetic.healthy", params={"axis": "approved"})
@pytest.mark.parametrize("axis", [pytest.param(1, id="token=synthetic-raw-parameter")])
def test_healthy(axis):
    if os.environ["PYTEST_SCOPE_FIXTURE_ENABLED"] == "1":
        start = json.loads(Path("on.sqlite.start.json").read_text())
        assert start["expected_workers"]
        assert start["inventory"]["required"]
    assert axis == 1
'''


def _runs(directory, inventory, *options):
    common = ("-p", "xdist", *options)
    source_hashes = _source_hashes(directory)
    off, native_off, _ = _run_pytest(directory, "off", options=common)
    on, native_on, base = _run_pytest(directory, "on", build="synthetic-distributed", options=(
        *common, "--evidattice-inventory", str(inventory),
    ))
    assert (on.returncode, native_on) == (off.returncode, native_off), (on.stdout, on.stderr, off.stdout, off.stderr)
    assert source_hashes == _source_hashes(directory)
    assert not base.exists()
    start = json.loads(base.with_suffix(".sqlite.start.json").read_text())
    final = json.loads(base.with_suffix(".sqlite.final.json").read_text())
    assert final["complete"] is True and final["session_exit"] == off.returncode
    return off, native_off, start, final


def test_pytest_distributed_crash_and_reassignment_keep_healthy_neighbor_evidence(tmp_path):
    directory = tmp_path / "suite"
    _suite(directory, {"test_cases.py": '''
        import json
        import os
        from pathlib import Path
        import pytest

        @pytest.mark.evidattice(scenario="synthetic.crash")
        def test_crash():
            if os.environ["PYTEST_SCOPE_FIXTURE_ENABLED"] == "1":
                start = json.loads(Path("on.sqlite.start.json").read_text())
                assert start["collection_status"] == "reconciled"
                assert len(start["collection"]) == 2
            os._exit(17)

        @pytest.mark.evidattice(scenario="synthetic.healthy")
        def test_healthy():
            assert True
    '''}, _CONTROLLER_REPORTS)
    inventory = _inventory(directory, "synthetic.crash", "synthetic.healthy", "synthetic.not-collected")
    off, native, start, final = _runs(directory, inventory, "-n", "1", "--dist=load", "--max-worker-restart=1")
    assert off.returncode == 1
    assert [phase for phase in native["phases"] if phase[0].endswith("::test_crash")] == [
        ["test_cases.py::test_crash", "???", "failed"], ["test_cases.py::test_crash", "setup", "passed"],
    ]
    assert len(start["expected_workers"]) == 1
    assert [(row["worker"], row["generation"], row["state"]) for row in final["workers"]] == [
        ("worker:1", 1, "lost"), ("worker:1", 2, "finished"),
    ]
    first, second = final["attempts"]
    assert [(row["slot"], row["generation"], row["state"]) for row in (first, second)] == [
        ("test:1", 1, "crashed"), ("test:2", 2, "completed"),
    ]
    assert first["id"] != second["id"]
    assert first["reports"][-1] == {"phase": "crash", "outcome": "failed", "initial_outcome": "failed"}
    coverage = {row["scenario"]: row["status"] for row in final["coverage"]["requirements"]}
    assert coverage == {"synthetic.crash": "unknown", "synthetic.healthy": "observed", "synthetic.not-collected": "unknown"}
    assert final["coverage"]["status"] == "unknown"
    source, = final["sources"]
    assert source["slot"] == "worker:1:2"
    recording = directory / source["path"]
    assert sha256(recording.read_bytes()).hexdigest() == source["sha256"]
    assert recording.stat().st_size == source["size"]
    with _portable_read(recording, tmp_path / "replacement-readback") as reader:
        assert reader.execute("SELECT run_id,close_state FROM runs").fetchall() == [(source["run_id"], "clean")]
        assert reader.execute("SELECT execution_id,scenario_id FROM scenario_executions").fetchall() == [
            (second["execution_id"], "synthetic.healthy"),
        ]


def test_pytest_distributed_collection_mismatch_is_native_and_unknown(tmp_path):
    directory = tmp_path / "suite"
    _suite(directory, {"test_cases.py": '''
        import os
        import pytest

        @pytest.mark.evidattice(scenario="synthetic.healthy")
        def test_healthy():
            assert True

        if os.environ["PYTEST_XDIST_WORKER"] == "gw0":
            def test_extra():
                assert True
    '''}, _CONTROLLER_REPORTS)
    off, native, start, final = _runs(directory, _inventory(directory, "synthetic.healthy"), "-n", "2", "--dist=load")
    assert off.returncode == 1 and "Different tests were collected" in off.stdout
    assert native["phases"] == []
    assert start["collection_status"] == final["collection_status"] == "mismatch"
    assert final["attempts"] == []
    assert final["coverage"]["requirements"][0]["status"] == "unknown"


@pytest.mark.parametrize("scheduler", ["load", "loadscope"])
def test_pytest_distributed_reopens_two_workers_and_limits_unsupported_assignment(tmp_path, scheduler):
    directory = tmp_path / "suite"
    _suite(directory, {"test_cases.py": _HEALTHY_SUITE, "test_neighbor.py": '''
        import pytest

        @pytest.mark.evidattice(scenario="synthetic.neighbor")
        def test_neighbor():
            assert True
    '''}, _CONTROLLER_REPORTS)
    inventory = _inventory(directory, "synthetic.healthy", "synthetic.neighbor")
    required = json.loads(inventory.read_text())
    required["required"][0]["variant"] = {"axis": "approved"}
    inventory.write_text(json.dumps(required))
    off, _, start, final = _runs(directory, inventory, "-n", "2", f"--dist={scheduler}")
    assert off.returncode == 0
    assert len(start["expected_workers"]) == len(final["workers"]) == len(final["sources"]) == 2
    assert sorted(worker["state"] for worker in final["workers"]) == ["finished", "finished"]
    assert b"synthetic-raw-parameter" not in json.dumps(final).encode()
    requirements = final["coverage"]["requirements"]
    if scheduler == "load":
        assert final["attribution"] == "supported"
        assert {row["slot"] for row in final["attempts"]} == {"test:1", "test:2"}
        assert [row["status"] for row in requirements] == ["observed", "observed"]
    else:
        assert final["attribution"] == "partial"
        assert {row["slot"] for row in final["attempts"]} == {"test:1", "test:2"}
        assert [row["status"] for row in requirements] == ["observed", "observed"]
        assert final["coverage"]["status"] == "unknown"


def test_pytest_distributed_interrupt_keeps_native_exit_and_unstarted_case(tmp_path):
    directory = tmp_path / "suite"
    _suite(directory, {"test_cases.py": '''
        import pytest

        @pytest.mark.evidattice(scenario="synthetic.interrupt")
        def test_interrupt():
            raise KeyboardInterrupt

        @pytest.mark.evidattice(scenario="synthetic.unstarted")
        def test_unstarted():
            raise AssertionError("should not start")
    '''}, _CONTROLLER_REPORTS)
    inventory = _inventory(directory, "synthetic.interrupt", "synthetic.unstarted")
    off, native, _, final = _runs(directory, inventory, "-n", "1", "--dist=load", "--max-worker-restart=0")
    assert off.returncode == 2
    assert all(not phase[0].endswith("::test_unstarted") for phase in native["phases"])
    assert len(final["attempts"]) == 1
    attempt, = final["attempts"]
    assert (attempt["slot"], attempt["state"]) == ("test:1", "interrupted")
    requirements = {row["scenario"]: row for row in final["coverage"]["requirements"]}
    assert requirements["synthetic.interrupt"]["status"] == requirements["synthetic.unstarted"]["status"] == "unknown"
    assert final["stop_reason"] == "interrupt"
    assert final["slots"][1]["state"] == "canceled"


def test_pytest_distributed_maxfail_keeps_native_stop_and_canceled_slots(tmp_path):
    directory = tmp_path / "suite"
    _suite(directory, {"test_cases.py": '''
        import pytest

        @pytest.mark.evidattice(scenario="synthetic.failure")
        def test_first_failure():
            raise AssertionError("synthetic call failure")

        @pytest.mark.evidattice(scenario="synthetic.unstarted", params={"variant": "approved"})
        @pytest.mark.parametrize("variant", range(5))
        def test_unstarted(variant):
            assert True
    '''}, _CONTROLLER_REPORTS)
    inventory = _inventory(directory, "synthetic.failure")
    off, _, _, final = _runs(directory, inventory, "-n", "1", "--dist=load", "--maxfail=1")
    assert off.returncode in {1, 2}
    assert final["stop_reason"] == "maxfail"
    assert any(row["scenario"] == "synthetic.unstarted" and row["state"] == "canceled" for row in final["slots"])


@pytest.mark.parametrize("stop", ["maxfail", "interrupt"])
def test_pytest_distributed_unfamiliar_scheduler_keeps_witnessed_work(tmp_path, stop):
    directory = tmp_path / "suite"
    first_action = (
        'raise AssertionError("synthetic first call failure")'
        if stop == "maxfail" else "os.kill(os.getpid(), signal.SIGINT)"
    )
    _suite(directory, {"test_cases.py": f'''
        import os
        import signal
        import pytest

        @pytest.mark.evidattice(scenario="synthetic.stop")
        def test_first():
            {first_action}

        @pytest.mark.parametrize("index", range(5))
        def test_unseen(index):
            raise AssertionError("unseen test should not start")
    '''}, _CONTROLLER_REPORTS)
    inventory = _inventory(directory, "synthetic.stop")
    off, native, _, final = _runs(
        directory, inventory, "-n", "1", "--dist=loadscope", "--maxfail=1", "--max-worker-restart=0",
    )
    assert off.returncode == 2
    assert len(final["slots"]) == 6
    first, *unseen = final["slots"]
    assert all(row["state"] == "unknown" and row["attempts"] == [] for row in unseen)

    if stop == "maxfail":
        assert ["test_cases.py::test_first", "call", "failed"] in native["phases"]
        assert first["state"] == "completed"
        attempt, = final["attempts"]
        assert attempt["slot"] == "test:1"
        assert first["attempts"] == [attempt["id"]]
        source, = final["sources"]
        with _portable_read(directory / source["path"], tmp_path / "failure-readback") as reader:
            assert reader.execute("SELECT run_id FROM runs").fetchone() == (source["run_id"],)
            assert reader.execute(
                "SELECT execution_id FROM scenario_executions WHERE scenario_id = 'synthetic.stop'",
            ).fetchall() == [(attempt["execution_id"],)]
        coverage = reconcile_manifests(directory / "on.sqlite.start.json", directory / "on.sqlite.final.json",
                                       inventory_path=inventory)
        requirement, = coverage["requirements"]
        assert requirement["status"] == "observed" and requirement["attempts"] == [attempt["id"]]
        assert coverage["status"] == "unknown"
    else:
        assert all(phase != ["test_cases.py::test_first", "call", "failed"] for phase in native["phases"])
        assert final["coverage"]["requirements"][0]["status"] == "unknown"
    assert final["stop_reason"] == stop


@pytest.mark.parametrize("scheduler", ["load", "worksteal"])
def test_pytest_distributed_native_rerun_reassigns_crashed_attempt(tmp_path, scheduler):
    directory = tmp_path / "suite"
    _suite(directory, {"test_cases.py": '''
        import os
        from pathlib import Path
        import pytest

        @pytest.mark.evidattice(scenario="synthetic.crash-rerun")
        @pytest.mark.flaky(reruns=1)
        def test_crash_rerun():
            marker = Path("first-crash-" + os.environ["PYTEST_SCOPE_FIXTURE_ENABLED"])
            if not marker.exists():
                marker.write_text("synthetic first attempt")
                os._exit(17)

        call_count = 0

        @pytest.mark.evidattice(scenario="synthetic.ordinary-rerun")
        @pytest.mark.flaky(reruns=1)
        def test_ordinary_rerun():
            global call_count
            call_count += 1
            assert call_count == 2
    '''}, _CONTROLLER_REPORTS)
    inventory = _inventory(directory, "synthetic.crash-rerun", "synthetic.ordinary-rerun")
    off, native, start, final = _runs(
        directory, inventory, "-n", "1", f"--dist={scheduler}", "--max-worker-restart=1",
        "-p", "pytest_rerunfailures",
    )
    assert start["scheduler"] == scheduler
    assert final["attribution"] == ("supported" if scheduler == "load" else "partial")
    assert off.returncode == 0
    assert ["test_cases.py::test_crash_rerun", "???", "rerun"] in native["phases"]
    assert ["test_cases.py::test_crash_rerun", "call", "passed"] in native["phases"]
    assert ["test_cases.py::test_ordinary_rerun", "call", "rerun"] in native["phases"]
    crashed, repeated = [attempt for attempt in final["attempts"] if attempt["slot"] == "test:1"]
    assert crashed["id"] != repeated["id"] and crashed["generation"] != repeated["generation"]
    assert crashed["state"] == "crashed" and repeated["state"] == "completed"
    assert crashed["reports"][-1] == {"phase": "crash", "initial_outcome": "failed", "outcome": "rerun"}
    failed, passed = [attempt for attempt in final["attempts"] if attempt["slot"] == "test:2"]
    assert failed["execution_id"] != passed["execution_id"] and failed["generation"] == passed["generation"]
    assert failed["state"] == "rerun" and passed["state"] == "completed"
    assert [(row["generation"], row["state"]) for row in final["workers"]] == [(1, "lost"), (2, "finished")]
    assert (crashed["source_slot"], crashed["execution_id"]) == ("worker:1:1", None)
    source, = final["sources"]
    assert source["slot"] == repeated["source_slot"] == "worker:1:2"
    with _portable_read(directory / source["path"], tmp_path / "reopened-worker") as reader:
        assert reader.execute("SELECT run_id,close_state FROM runs").fetchall() == [(source["run_id"], "clean")]
        assert reader.execute("SELECT execution_id,scenario_id FROM scenario_executions ORDER BY rowid").fetchall() == [
            (repeated["execution_id"], "synthetic.crash-rerun"),
            (failed["execution_id"], "synthetic.ordinary-rerun"),
            (passed["execution_id"], "synthetic.ordinary-rerun"),
        ]
    reopened = reconcile_manifests(directory / "on.sqlite.start.json", directory / "on.sqlite.final.json",
                                   inventory_path=inventory)
    assert reopened == final["coverage"]
    assert reopened["status"] == "unknown"
    sources = {row["slot"]: row["status"] for row in reopened["sources"]}
    assert sources == {"worker:1:1": "missing", "worker:1:2": "available"}
    coverage = {row["scenario"]: (row["status"], row["attempts"]) for row in reopened["requirements"]}
    assert coverage == {
        "synthetic.crash-rerun": ("unknown", [repeated["id"]]),
        "synthetic.ordinary-rerun": ("observed", [failed["id"], passed["id"]]),
    }
