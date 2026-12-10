"""Exercise real pytest retry and stop paths through portable evidence."""
import json

import pytest

from tests.test_pytest_scope import _portable_read, _run_pytest, _source_hashes, _suite


def _inventory(directory, *scenarios):
    path = directory / "required.json"
    path.write_text(json.dumps({
        "schema": 1,
        "required": [
            {"scenario": scenario, "version": "1", "variant": {}, "min_attempts": 1,
             "sources": [{"slot": "attempt", "profile": "pytest"}], "allow_na": []}
            for scenario in scenarios
        ],
        "late_sources": [],
    }), encoding="utf-8")
    return path


def _compare_runs(directory, inventory, options=()):
    original = _source_hashes(directory)
    off, before, _ = _run_pytest(directory, "off", options=options)
    on, after, recording = _run_pytest(
        directory, "on", build="synthetic-build", options=(*options, "--evidattice-inventory", str(inventory)),
    )
    assert on.returncode == off.returncode and before == after
    assert _source_hashes(directory) == original
    (directory / "native-transcript.json").write_text(json.dumps({
        "source_sha256": original,
        "capture_off": {"command": off.args, "exit": off.returncode, "stdout": off.stdout, "stderr": off.stderr},
        "capture_on": {"command": on.args, "exit": on.returncode, "stdout": on.stdout, "stderr": on.stderr},
    }, indent=2) + "\n", encoding="utf-8")
    start = json.loads(recording.with_suffix(".sqlite.start.json").read_text(encoding="utf-8"))
    final = json.loads(recording.with_suffix(".sqlite.final.json").read_text(encoding="utf-8"))
    assert final["session_exit"] == on.returncode
    return before, recording, start, final


def test_pytest_attempts_split_serial_reruns_and_keep_initial_report(tmp_path):
    directory = tmp_path / "suite"
    _suite(directory, {"test_retry.py": '''
        from pathlib import Path
        import os
        import pytest

        calls = 0

        @pytest.mark.evidattice(scenario="synthetic.retry")
        @pytest.mark.flaky(reruns=1)
        def test_retry():
            if os.environ["PYTEST_SCOPE_FIXTURE_ENABLED"] == "1":
                assert Path("on.sqlite.start.json").is_file()
            global calls
            calls += 1
            assert calls == 2
    '''})
    inventory = _inventory(directory, "synthetic.retry")
    native, recording, _, final = _compare_runs(directory, inventory, ("-p", "pytest_rerunfailures"))
    assert native["exit"] == 0
    assert [row[2] for row in native["phases"] if row[1] == "call"] == ["rerun", "passed"]
    first, second = final["attempts"]
    assert first["slot"] == second["slot"] == "test:1"
    assert first["id"] != second["id"] and first["execution_id"] != second["execution_id"]
    assert first["state"] == "rerun" and second["state"] == "completed"
    assert {"phase": "call", "initial_outcome": "failed", "outcome": "rerun"} in first["reports"]
    assert {"phase": "call", "initial_outcome": "passed", "outcome": "passed"} in second["reports"]

    with _portable_read(recording, tmp_path / "readback") as db:
        assert db.execute(
            "SELECT execution_id,kind FROM events WHERE kind LIKE 'pytest.call.%' ORDER BY rowid"
        ).fetchall() == [
            (first["execution_id"], "pytest.call.failed"),
            (first["execution_id"], "pytest.call.rerun"),
            (second["execution_id"], "pytest.call.passed"),
        ]


@pytest.mark.parametrize(("options", "stop", "exitcode"), [
    (("-x",), "assert False", 1),
    (("--maxfail=1",), "assert False", 1),
    ((), "os.kill(os.getpid(), signal.SIGINT)", 2),
])
def test_pytest_attempts_keep_required_slots_visible_at_stop(tmp_path, options, stop, exitcode):
    directory = tmp_path / "suite"
    _suite(directory, {"test_stop.py": f'''
        import os
        import signal
        import pytest

        @pytest.mark.evidattice(scenario="synthetic.stop")
        def test_stop():
            {stop}

        @pytest.mark.evidattice(scenario="synthetic.unreached")
        def test_unreached():
            pass
    '''})
    inventory = _inventory(directory, "synthetic.stop", "synthetic.unreached")
    native, _, start, final = _compare_runs(directory, inventory, options)
    assert native["exit"] == exitcode
    assert [entry["scenario"] for entry in start["collection"]] == ["synthetic.stop", "synthetic.unreached"]
    assert all(attempt["slot"] != "test:2" for attempt in final["attempts"])
    assert final["coverage"]["requirements"][1]["status"] == "unknown"
    unstarted = next(slot for slot in final["slots"] if slot["slot"] == "test:2")
    assert unstarted["state"] == "canceled" and unstarted["attempts"] == []
    assert unstarted["reason"] == ("interrupt" if exitcode == 2 else "maxfail")
    if exitcode == 2:
        assert final["attempts"][0]["state"] == "interrupted"
