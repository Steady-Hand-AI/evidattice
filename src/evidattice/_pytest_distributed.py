"""Local controller transport for pytest-xdist's native workers and reports."""

from __future__ import annotations

from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
import json
import logging
from pathlib import Path
import re
from uuid import uuid4

import pytest

from ._pytest_inventory import _mcp_turn_descriptor, _skip_condition, _skipped_before_teardown, atomic_json


_LOGGER = logging.getLogger(__name__)
_KEY = "evidattice_scope"
_ATTEMPT = "evidattice_attempt"
_ATTEMPTS = "evidattice_attempts"
_PHASES = {"setup", "call", "teardown"}
_OUTCOMES = {"passed", "failed", "skipped", "rerun"}
_STATES = {"started", "completed", "skipped", "rerun", "interrupted", "incomplete"}
_ID = re.compile("[0-9a-f]{32}")
_SLOT = re.compile(r"test:([1-9][0-9]{0,8})")
_COLLECTION_LIMIT = 16 * 1024 * 1024
_FAILURE_LIMIT_STOP = re.compile(r"stopping after ([1-9][0-9]*) failures?")


def worker_configuration(config: pytest.Config) -> dict | None:
    return getattr(config, "workerinput", {}).get(_KEY)


def write_worker_collection(worker: dict, collection: list, deselected: list, collection_status: str) -> None:
    try:
        atomic_json(Path(worker["collection_path"]), {
            "collection": collection,
            "deselected": deselected,
            "collection_status": "reconciled" if collection_status == "complete" else collection_status,
        })
    except (OSError, ValueError):
        _LOGGER.warning("Evidattice could not send worker collection evidence.")


def _identifier(value):
    return value if type(value) is str and _ID.fullmatch(value) else None


def _outcome(value):
    return value if type(value) is str and value in _OUTCOMES else None


@dataclass(slots=True)
class _Worker:
    slot: int
    generation: int
    recording: Path
    collection_path: Path
    transport: bool
    state: str = "registered"
    exit: int | None = None
    collection_status: str = "unknown"
    ids: tuple[str, ...] | None = None
    source: dict | None = None

    @property
    def worker(self) -> str:
        return f"worker:{self.slot}"

    @property
    def source_slot(self) -> str:
        return f"{self.worker}:{self.generation}"

    def fields(self) -> dict:
        return {"worker": self.worker, "generation": self.generation, "source_slot": self.source_slot, "profile": "pytest"}

    def record(self) -> dict:
        return {
            **self.fields(), "state": self.state, "exitstatus": self.exit,
            "collection_status": self.collection_status,
            "path": self.recording.name if self.transport else None,
        }

    def read_collection(self) -> tuple[list, list, str]:
        if not self.transport:
            return [], [], "unknown"
        try:
            with self.collection_path.open("rb") as path:
                data = path.read(_COLLECTION_LIMIT + 1)
            if len(data) > _COLLECTION_LIMIT:
                raise ValueError("collection too large")
            value = json.loads(data)
            items, removed, status = value["collection"], value["deselected"], value["collection_status"]
            if type(items) is not list or type(removed) is not list or status not in {"reconciled", "failed", "unknown"}:
                raise ValueError("invalid collection")
            if self.ids is None or len(items) != len(self.ids) or any(
                type(item) is not dict or item.get("slot") != f"test:{index}"
                for index, item in enumerate(items, 1)
            ):
                return [], [], "mismatch"
            if any(type(item) is not dict for item in removed):
                raise ValueError("invalid deselection")
            return items, removed, status
        except (OSError, ValueError, TypeError, KeyError):
            return [], [], "unknown"


class DistributedCapture:
    """Observe xdist without selecting the scheduler or changing its decisions."""

    def __init__(self, config: pytest.Config, base_path: Path, manifest):
        self._config = config
        self._manifest = manifest
        self._directory = Path(base_path).absolute().parent
        self._file_prefix = f"pytest-{uuid4().hex}"
        self._verified = False
        self._xdist_supported = False
        self._native_stop: str | None = None
        self._expected_count = 0
        self._spec_slots: dict[int, int] = {}
        self._generations: dict[int, int] = {}
        self._workers: dict[object, _Worker] = {}
        self._reference: tuple[list, list, tuple[str, ...]] | None = None
        self._started = False
        self._collection_failed = False
        self._issues: set[str] = set()
        self._attempts: dict[str, dict] = {}
        self._latest: dict[tuple[str, str], dict] = {}

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_setupnodes(self, specs):
        self._expected_count = len(specs)
        self._spec_slots = {id(spec): index for index, spec in enumerate(specs, 1)}

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node):
        spec = node.gateway.spec
        slot = self._spec_slots.setdefault(id(spec), len(self._spec_slots) + 1)
        generation = self._generations.get(slot, 0) + 1
        self._generations[slot] = generation
        name = f"{self._file_prefix}-worker-{slot}-{generation}"
        worker = _Worker(
            slot, generation, self._directory / f"{name}.sqlite", self._directory / f"{name}.collection.json",
            bool(spec.popen) and not bool(spec.via),
        )
        self._workers[node] = worker
        node.workerinput[_KEY] = {
            **worker.fields(), "path": str(worker.recording), "collection_path": str(worker.collection_path),
            "transport": worker.transport, "inventory": self._manifest.inventory,
            "suite_run_id": self._manifest.suite_run_id,
        }
        if not worker.transport:
            self._issues.add("worker_transport_unsupported")

    @pytest.hookimpl(optionalhook=True, wrapper=True, tryfirst=True)
    def pytest_xdist_make_scheduler(self, config):
        scheduler = yield
        try:
            self._xdist_supported = version("pytest-xdist") == "3.8.0"
        except PackageNotFoundError:
            pass
        if config.getoption("dist") == "load" and self._xdist_supported:
            from xdist.scheduler.load import LoadScheduling

            self._verified = type(scheduler) is LoadScheduling
        if not self._verified:
            self._issues.add("scheduler_attribution_unsupported")
            self._start()
        return scheduler

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodeready(self, node):
        self._workers[node].state = "ready"

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids):
        worker = self._workers[node]
        worker.ids = tuple(ids)
        collection, deselected, worker.collection_status = worker.read_collection()
        if worker.collection_status == "reconciled":
            current = (collection, deselected, worker.ids)
            if self._reference is None:
                self._reference = current
            elif current != self._reference:
                worker.collection_status = "mismatch"
        if worker.collection_status != "reconciled":
            self._issues.add(f"worker_collection_{worker.collection_status}")
        if sum(worker.ids is not None for worker in self._workers.values()) >= self._expected_count:
            self._start()

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        self._remember_failure_limit()
        worker = self._workers[node]
        output = getattr(node, "workeroutput", {})
        reported = output.get("exitstatus")
        if type(reported) is int:
            worker.exit = reported
        if worker.exit == int(pytest.ExitCode.INTERRUPTED):
            self._native_stop = self._native_stop or "interrupt"
            worker.state = "interrupted"
        elif error is not None:
            worker.state = "lost"
        else:
            worker.state = "finished"
        if worker.state != "finished":
            self._issues.add(f"worker_{worker.state}")
        source = output.get(_KEY)
        if worker.transport and type(source) is dict and (
            source.get("slot"), source.get("profile"), source.get("path")
        ) == (worker.source_slot, "pytest", worker.recording.name):
            worker.source = source
        attempts = output.get(_ATTEMPTS)
        if type(attempts) is list:
            for attempt in attempts:
                self._merge_worker_attempt(worker, attempt)

    def pytest_collectreport(self, report):
        self._remember_failure_limit()
        self._collection_failed |= report.failed

    def _slot(self, worker: _Worker, index, nodeid: str) -> str | None:
        if (worker.collection_status == "reconciled" and worker.ids is not None
                and type(index) is int and 0 <= index < len(worker.ids) and worker.ids[index] == nodeid):
            return f"test:{index + 1}"
        return None

    def _new_attempt(self, worker: _Worker, nodeid: str, slot: str | None, identifier: str, execution_id) -> dict:
        attempt = {
            **worker.fields(), "slot": slot, "id": identifier, "execution_id": execution_id,
            "state": "started", "reports": [],
        }
        if slot is None:
            self._issues.add("attempt_assignment_unavailable")
        self._attempts[identifier] = attempt
        self._latest[worker.source_slot, nodeid] = attempt
        return attempt

    def _conflicting_attempt(self, attempt):
        if not self._verified:
            attempt["slot"] = None
        attempt["execution_id"] = None
        self._issues.add("attempt_metadata_conflict")

    def _merge_worker_attempt(self, worker: _Worker, evidence) -> None:
        if type(evidence) is not dict or type(evidence.get("reports")) is not list:
            self._issues.add("worker_attempt_metadata_invalid")
            return
        identifier = _identifier(evidence.get("id"))
        worker_slot = evidence.get("slot")
        match = _SLOT.fullmatch(worker_slot) if type(worker_slot) is str else None
        if identifier is None or match is None or not worker.ids:
            self._issues.add("worker_attempt_metadata_invalid")
            return
        index = int(match[1]) - 1
        if index >= len(worker.ids):
            self._issues.add("worker_attempt_metadata_invalid")
            return
        nodeid = worker.ids[index]
        slot = self._slot(worker, index, nodeid)
        execution_id = _identifier(evidence.get("execution_id"))
        attempt = self._attempts.get(identifier)
        if not self._verified and (attempt is None or attempt["slot"] is None):
            # The worker summary cannot independently establish a dispatch.
            slot = None
        if attempt is None:
            attempt = self._new_attempt(worker, nodeid, slot, identifier, execution_id)
        elif (attempt["source_slot"], attempt["slot"], attempt["execution_id"]) != (worker.source_slot, slot, execution_id):
            self._conflicting_attempt(attempt)
            return

        received = {report["phase"]: report for report in attempt["reports"]}
        merged = []
        for report in evidence["reports"]:
            if type(report) is not dict or type(report.get("phase")) is not str or report["phase"] not in _PHASES:
                self._issues.add("worker_attempt_metadata_invalid")
                continue
            phase = report["phase"]
            merged.append(received.pop(phase) if phase in received else {
                "phase": phase, "outcome": _outcome(report.get("outcome")),
                "initial_outcome": _outcome(report.get("initial_outcome")),
            })
        attempt["reports"] = merged + list(received.values())
        turns = evidence.get("mcp_turns")
        if turns is not None and worker.transport and worker.state == "finished" and slot is not None:
            if type(turns) is list:
                accepted = []
                for turn in turns:
                    try:
                        accepted.append(_mcp_turn_descriptor(turn))
                    except ValueError:
                        self._issues.add("worker_attempt_metadata_invalid")
                if accepted:
                    attempt["mcp_turns"] = accepted
            else:
                self._issues.add("worker_attempt_metadata_invalid")
        state = evidence.get("state")
        if attempt["state"] in {"started", "completed"} and type(state) is str and state in _STATES:
            attempt["state"] = state

    def pytest_runtest_logreport(self, report):
        self._remember_failure_limit()
        worker = self._workers.get(getattr(report, "node", None))
        if worker is None or report.when not in _PHASES or report.outcome not in _OUTCOMES:
            return
        evidence = getattr(report, _ATTEMPT, None)
        identifier = _identifier(evidence.get("id")) if type(evidence) is dict else None
        execution_id = _identifier(evidence.get("execution_id")) if identifier is not None else None
        slot = None
        if self._verified or execution_id is not None:
            slot = self._slot(worker, getattr(report, "item_index", None), report.nodeid)
        if identifier is None:
            self._issues.add("attempt_metadata_unavailable")
            attempt = self._latest.get((worker.source_slot, report.nodeid))
            if (attempt is None or report.when == "setup" or attempt["state"] != "started"
                    or (not self._verified and attempt["execution_id"] is not None)):
                attempt = self._new_attempt(worker, report.nodeid, slot, uuid4().hex, None)
            initial = None
        else:
            attempt = self._attempts.get(identifier)
            if attempt is None:
                attempt = self._new_attempt(worker, report.nodeid, slot, identifier, execution_id)
            elif (attempt["source_slot"], attempt["slot"], attempt["execution_id"]) != (worker.source_slot, slot, execution_id):
                self._conflicting_attempt(attempt)
                return
            initial = evidence.get("initial_outcome")
        native = {"phase": report.when, "outcome": report.outcome, "initial_outcome": _outcome(initial)}
        if report.outcome == "skipped" and initial == "skipped":
            condition = _skip_condition(evidence.get("skip_condition"))
            if condition is not None:
                native["skip_condition"] = condition
        attempt["reports"].append(native)
        if report.outcome == "rerun":
            attempt["state"] = "rerun"
        elif report.when == "teardown" and attempt["state"] == "started":
            attempt["state"] = "skipped" if _skipped_before_teardown(attempt["reports"]) else "completed"

    @pytest.hookimpl(optionalhook=True, wrapper=True, tryfirst=True)
    def pytest_handlecrashitem(self, crashitem, report):
        initial = report.outcome
        result = yield
        worker = self._workers.get(getattr(report, "node", None))
        if worker is not None:
            matches = [index for index, nodeid in enumerate(worker.ids or ()) if nodeid == crashitem]
            # A crash hook names the failed worker and its item. Its reconciled
            # collection can identify that slot without a scheduler assignment.
            slot = self._slot(worker, matches[0], crashitem) if len(matches) == 1 else None
            attempt = self._latest.get((worker.source_slot, crashitem))
            if (attempt is None or attempt["state"] == "rerun" or attempt["slot"] not in (None, slot)
                    or (not self._verified and attempt["state"] not in {"started", "interrupted"})):
                attempt = self._new_attempt(worker, crashitem, slot, uuid4().hex, None)
            else:
                attempt["slot"] = slot
            attempt["state"] = "interrupted" if worker.state == "interrupted" else "crashed"
            attempt["reports"].append({"phase": "crash", "outcome": _outcome(report.outcome), "initial_outcome": initial})
        return result

    def _collection(self):
        workers = self._workers.values()
        collection, deselected, _ = self._reference or ([], [], ())
        if any(worker.collection_status == "mismatch" for worker in workers):
            status = "mismatch"
        elif self._collection_failed or any(worker.collection_status == "failed" for worker in workers):
            status = "failed"
        elif sum(worker.collection_status == "reconciled" for worker in workers) >= max(1, self._expected_count):
            status = "reconciled"
        else:
            status = "unknown"
        return collection, deselected, status

    def _expected_workers(self, *, final=False):
        workers = [worker.record() for worker in self._workers.values()]
        if final:
            for worker in workers:
                if worker["state"] in {"registered", "ready"}:
                    worker.update(last_state=worker["state"], state="unknown")
        workers.extend({
            "worker": f"worker:{slot}", "generation": 1, "source_slot": f"worker:{slot}:1", "profile": "pytest",
            "state": "expected", "exitstatus": None, "collection_status": "unknown", "path": None,
        } for slot in range(1, self._expected_count + 1) if slot not in self._generations)
        return workers

    def _start(self):
        if self._started:
            return
        self._started = True
        collection, deselected, status = self._collection()
        try:
            self._manifest.write_start(
                collection=collection, deselected=deselected, expected_workers=self._expected_workers(),
                collection_status=status,
            )
        except (OSError, ValueError):
            self._issues.add("start_manifest_unavailable")
            _LOGGER.warning("Evidattice could not write the pytest start manifest.")

    def _remember_failure_limit(self):
        if self._native_stop is not None or not self._xdist_supported:
            return
        limit = self._config.getoption("maxfail")
        distributed = self._config.pluginmanager.get_plugin("dsession")
        stop = getattr(distributed, "shouldstop", None)
        count = getattr(distributed, "countfailures", 0)
        # xdist may overwrite its stop flag when a later worker exits.
        signal = _FAILURE_LIMIT_STOP.fullmatch(stop) if type(stop) is str else None
        if signal and limit and limit <= int(signal[1]) <= count:
            self._native_stop = "maxfail"

    @pytest.hookimpl(tryfirst=True)
    def pytest_keyboard_interrupt(self, excinfo):
        self._remember_failure_limit()
        if excinfo.type is KeyboardInterrupt:
            self._native_stop = self._native_stop or "interrupt"

    def _stop_reason(self, exitstatus):
        self._remember_failure_limit()
        if self._native_stop is not None:
            return self._native_stop
        return "interrupt" if exitstatus == pytest.ExitCode.INTERRUPTED else None

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_sessionfinish(self, session):
        try:
            return (yield)
        finally:
            self._start()
            collection, deselected, status = self._collection()
            exitstatus = session.exitstatus
            for attempt in self._attempts.values():
                if attempt["state"] == "started":
                    attempt["state"] = "interrupted" if exitstatus == pytest.ExitCode.INTERRUPTED else "incomplete"
            attribution = "supported" if self._verified else "unsupported"
            if not self._verified and any(attempt["slot"] is not None for attempt in self._attempts.values()):
                attribution = "partial"
            try:
                self._manifest.write_final(
                    collection=collection, deselected=deselected, workers=self._expected_workers(final=True),
                    attempts=list(self._attempts.values()),
                    sources=[worker.source for worker in self._workers.values() if worker.source is not None],
                    session_exit=int(exitstatus), collection_status=status,
                    attribution=attribution, issues=sorted(self._issues),
                    stop_reason=self._stop_reason(exitstatus),
                )
            except (OSError, ValueError):
                _LOGGER.warning("Evidattice could not write the pytest final manifest.")
