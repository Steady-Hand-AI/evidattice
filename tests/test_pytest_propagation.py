"""Exercise explicit scope transfer at the installed pytest entry point."""

import json
import os
from importlib.metadata import version

import pytest

from .test_pytest_scope import _portable_read, _run_pytest, _source_hashes, _suite


_CONCURRENT_SUITE = '''
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context, ContextVar, copy_context
import os
from pathlib import Path
import signal
from threading import Barrier

import pytest

from evidattice.pytest_scope import bind_scope, capture_scope, current_scenario


enabled = os.environ["PYTEST_SCOPE_FIXTURE_ENABLED"] == "1"
label = ContextVar("fixture_label", default="unbound")
expired_token = None


def observe(kind):
    owner = current_scenario()
    if owner is not None:
        write_event(owner, kind)


def write_event(owner, kind):
    owner.business_event(kind, source_id="fixture.propagation", source_event_id=kind,
                         component="fixture")


@pytest.mark.evidattice(scenario="propagation.thread")
def test_copied_threads():
    owner = current_scenario()
    assert (owner is not None) == enabled
    if enabled and Path("required.json").is_file():
        assert Path("capture-on.sqlite.start.json").is_file()
        assert not Path("capture-on.sqlite.final.json").exists()
    token = capture_scope()
    barrier = Barrier(2)

    def work(name):
        assert label.get() == name
        assert current_scenario() is owner
        with bind_scope(None):
            assert current_scenario() is None
            with bind_scope(token):
                assert current_scenario() is owner
                label.set(name + "-worker")
                barrier.wait(timeout=5)
                assert label.get() == name + "-worker"
                observe("fixture.thread." + name)
            assert current_scenario() is None
        assert current_scenario() is owner
        return label.get()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = []
        for name in ("first", "second"):
            reset = label.set(name)
            try:
                futures.append(Context().run(pool.submit, copy_context().run, work, name))
            finally:
                label.reset(reset)
        assert [future.result(timeout=5) for future in futures] == ["first-worker", "second-worker"]
        assert Context().run(pool.submit, current_scenario).result(timeout=5) is None
    assert label.get() == "unbound"
    assert current_scenario() is owner


@pytest.mark.asyncio
@pytest.mark.evidattice(scenario="propagation.async")
async def test_copied_tasks():
    owner = current_scenario()
    assert (owner is not None) == enabled
    token = capture_scope()
    first_started, second_started = asyncio.Event(), asyncio.Event()

    async def work(name, started, peer):
        assert current_scenario() is None
        assert label.get() == name
        with bind_scope(token):
            label.set(name + "-task")
            started.set()
            await asyncio.wait_for(peer.wait(), timeout=5)
            assert label.get() == name + "-task"
            assert current_scenario() is owner
            observe("fixture.async." + name)
        assert current_scenario() is None

    tasks = []
    for name, started, peer in (("first", first_started, second_started), ("second", second_started, first_started)):
        reset = label.set(name)
        try:
            with bind_scope(None):
                tasks.append(asyncio.create_task(work(name, started, peer), context=copy_context()))
        finally:
            label.reset(reset)
    await asyncio.gather(*tasks)
    assert label.get() == "unbound"
    assert current_scenario() is owner


@pytest.mark.asyncio
@pytest.mark.evidattice(scenario="propagation.canceled")
async def test_canceled_work():
    owner = current_scenario()
    assert (owner is not None) == enabled
    token = capture_scope()
    started = asyncio.Event()

    async def work():
        try:
            with bind_scope(token):
                assert current_scenario() is owner
                started.set()
                try:
                    await asyncio.Event().wait()
                    observe("fixture.cancel.completed")
                finally:
                    assert current_scenario() is owner
                    observe("fixture.cancel.cleanup")
        finally:
            assert current_scenario() is None

    with bind_scope(None):
        task = asyncio.create_task(work(), context=copy_context())
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert current_scenario() is owner


@pytest.mark.evidattice(scenario="propagation.unsupported")
def test_uncopied_thread():
    global expired_token
    owner = current_scenario()
    assert (owner is not None) == enabled
    expired_token = capture_scope()

    def raw_work():
        observe("fixture.raw.completed")
        assert current_scenario() is None
        assert capture_scope() is None

    # Start a real worker from a cold context. No token is passed to the job.
    with ThreadPoolExecutor(max_workers=1) as pool:
        Context().run(pool.submit, raw_work).result(timeout=5)
    assert current_scenario() is owner


@pytest.mark.evidattice(scenario="propagation.neighbor")
def test_neighbor_after_expiry():
    owner = current_scenario()
    assert (owner is not None) == enabled
    with bind_scope(expired_token):
        observe("fixture.expired.completed")
        assert current_scenario() is None
        assert capture_scope() is None
    assert current_scenario() is owner
    observe("fixture.neighbor.completed")
'''


_FORK_CASE = '''
@pytest.mark.evidattice(scenario="propagation.fork")
def test_inherited_writer():
    owner = current_scenario()
    assert (owner is not None) == enabled
    token = capture_scope()
    child = os.fork()
    if child == 0:
        # Keep a defective child from blocking the native runner indefinitely.
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.alarm(5)
        status = 41
        try:
            with bind_scope(token):
                if current_scenario() is None and capture_scope() is None:
                    if owner is None:
                        status = 0
                    else:
                        try:
                            write_event(owner, "fixture.fork.completed")
                        except RuntimeError as error:
                            if str(error) == "Use the behavior recorder from its creating process.":
                                status = 0
        finally:
            os._exit(status)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 0
    assert current_scenario() is owner
    observe("fixture.fork.rejected")
'''


def _requirements(fork_enabled):
    slots = {
        "thread": ["fixture.thread.first", "fixture.thread.second"],
        "async": ["fixture.async.first", "fixture.async.second"],
        "canceled": ["fixture.cancel.completed"],
        "unsupported": ["fixture.raw.completed", "fixture.expired.completed"],
        "neighbor": ["fixture.neighbor.completed"],
    }
    if fork_enabled:
        slots["fork"] = ["fixture.fork.completed"]
    return {
        "schema": 1,
        "required": [
            {
                "scenario": f"propagation.{scenario}", "version": "1", "variant": {},
                "min_attempts": 1, "allow_na": [],
                "sources": [{
                    "slot": "attempt", "profile": "pytest",
                    "observations": [{"source_id": "fixture.propagation", "kind": kind} for kind in kinds],
                }],
            }
            for scenario, kinds in slots.items()
        ],
        "late_sources": [],
    }


@pytest.mark.parametrize("with_inventory", (False, True), ids=("portable", "required-sources"))
def test_pytest_propagation_preserves_native_results_and_scope(tmp_path, with_inventory):
    directory = tmp_path / "propagation"
    fork_enabled = hasattr(os, "fork")
    source = _CONCURRENT_SUITE + (_FORK_CASE if fork_enabled else "")
    _suite(directory, {"test_concurrent.py": source})
    (directory / "pytest.ini").write_text(
        "[pytest]\nmarkers = evidattice: fixture scenario\nasyncio_default_fixture_loop_scope = function\n",
        encoding="utf-8",
    )
    inventory = directory / "required.json"
    contents = json.dumps(_requirements(fork_enabled), indent=2) + "\n"
    if with_inventory:
        inventory.write_text(contents, encoding="utf-8")
    before = _source_hashes(directory)
    plugin = ("-p", "pytest_asyncio.plugin")
    off, off_reports, off_recording = _run_pytest(directory, "capture-off", options=plugin)
    assert off.returncode == 0, off.stdout + off.stderr
    assert not off_recording.exists()
    options = plugin
    if with_inventory:
        options += ("--evidattice-inventory", str(inventory))
    on, on_reports, recording = _run_pytest(directory, "capture-on", build="fixture-concurrency", options=options)
    transcript = {"sources": before, "pytest": version("pytest"), "pytest-asyncio": version("pytest-asyncio")}
    for mode, result in (("off", off), ("on", on)):
        transcript[mode] = {"command": result.args, "exit": result.returncode,
                            "stdout": result.stdout, "stderr": result.stderr}
    (directory / "native-transcript.json").write_text(json.dumps(transcript, indent=2) + "\n", encoding="utf-8")
    assert on.returncode == 0, on.stdout + on.stderr
    assert off_reports == on_reports
    assert len(on_reports["phases"]) == (6 if fork_enabled else 5) * 3
    assert all(outcome == "passed" for _, _, outcome in on_reports["phases"])
    assert _source_hashes(directory) == before

    with _portable_read(recording, tmp_path / "portable") as reader:
        events = reader.execute(
            "SELECT s.scenario_id,s.execution_id,e.kind,json_extract(e.details_json,'$.phase') "
            "FROM events e JOIN scenario_executions s USING (run_id,execution_id) "
            "WHERE e.source_id='fixture.propagation' ORDER BY s.scenario_id,e.kind"
        ).fetchall()
    expected = [
        ("propagation.async", "fixture.async.first", "call"),
        ("propagation.async", "fixture.async.second", "call"),
        ("propagation.canceled", "fixture.cancel.cleanup", "call"),
    ]
    if fork_enabled:
        expected.append(("propagation.fork", "fixture.fork.rejected", "call"))
    expected.extend([
        ("propagation.neighbor", "fixture.neighbor.completed", "call"),
        ("propagation.thread", "fixture.thread.first", "call"),
        ("propagation.thread", "fixture.thread.second", "call"),
    ])
    assert [(scenario, kind, phase) for scenario, _, kind, phase in events] == expected
    ids = {}
    for scenario, execution, _, _ in events:
        assert ids.setdefault(scenario, execution) == execution
    assert len(set(ids.values())) == len(ids)

    if with_inventory:
        assert inventory.read_text(encoding="utf-8") == contents
        final = json.loads(recording.with_suffix(".sqlite.final.json").read_text(encoding="utf-8"))
        requirements = final["coverage"]["requirements"]
        by_scenario = {row["scenario"]: row["status"] for row in requirements}
        expected_coverage = {
            "propagation.thread": "observed",
            "propagation.async": "observed",
            "propagation.canceled": "unknown",
            "propagation.unsupported": "unknown",
            "propagation.neighbor": "observed",
        }
        if fork_enabled:
            expected_coverage["propagation.fork"] = "unknown"
        assert by_scenario == expected_coverage
