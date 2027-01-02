"""Controller-only pytest11 plugin writing canonical Schema v6 recordings."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from decimal import Decimal
import logging
import math
import os
from pathlib import Path
import sqlite3
import stat
import time
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    import pytest
else:
    try:
        import pytest
    except ImportError:
        pytest = None  # type: ignore[assignment]

from ._config import choice
from ._recorder import Recorder
from ._storage import _SQLITE_HEADER, _is_canonical_v6, connect, resolve_recording_path
from ._types import CaptureScope, RecorderError
from ._values import (
    MISSING,
    canonical_decimal,
    freeze,
    normalize_local_payload,
    validate_control,
)

__all__ = ["evidattice_scenario"]

_logger = logging.getLogger(__name__)
_PHASES = ("setup", "call", "teardown")
_PHASE_STATES = {"passed": "ok", "failed": "error", "skipped": "skip"}
_EVENTS_PROPERTY = "_evidattice_events"
_MEASUREMENT_STATES = ("present", "missing", "redacted", "censored")
_CHECK_STATES = ("pass", "fail", "unknown", "not_applicable", "skip")
_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")
_MeasurementState = Literal["present", "missing", "redacted", "censored"]
_CheckState = Literal["pass", "fail", "unknown", "not_applicable", "skip"]


def _noop_decorator(*dargs: Any, **dkwargs: Any) -> Any:
    if len(dargs) == 1 and not dkwargs and callable(dargs[0]):
        return dargs[0]

    def _wrap(fn: Any) -> Any:
        return fn

    return _wrap


_hookimpl: Any = _noop_decorator if pytest is None else pytest.hookimpl
_fixture: Any = _noop_decorator if pytest is None else pytest.fixture


def _worker_id(node: Any) -> str:
    return getattr(getattr(node, "gateway", None), "id", None) or "controller"


def _bounded_control(text: str) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) > 256:
        encoded = encoded[:256]
    return encoded.decode("utf-8", errors="ignore")


def _preflight_recording_target(raw_path: str | os.PathLike[str]) -> Path:
    """Validate the recording target with zero SQLite sidecar writes or locks."""
    resolved = resolve_recording_path(raw_path)
    target = Path(resolved).absolute()
    if os.path.islink(target):
        raise FileExistsError("The recording destination cannot be a symbolic link")
    if not target.parent.is_dir():
        raise FileNotFoundError("The recording's parent directory must already exist")
    if any(os.path.islink(str(target) + suffix) for suffix in _SIDECAR_SUFFIXES):
        raise FileExistsError("The recording destination has a symbolic link SQLite sidecar")
    if not os.path.lexists(target):
        if any(os.path.lexists(str(target) + suffix) for suffix in _SIDECAR_SUFFIXES):
            raise FileExistsError("The recording or a SQLite sidecar already exists")
        return target
    st = target.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise FileExistsError("The recording destination must be a regular file")
    if st.st_size < 100:
        raise FileExistsError("The recording destination is not a valid Evidattice schema 6 database")
    with target.open("rb") as handle:
        if handle.read(16) != _SQLITE_HEADER:
            raise FileExistsError("The recording destination is not a valid Evidattice schema 6 database")
    try:
        if os.path.lexists(str(target) + "-wal"):
            with closing(connect(target, readonly=True, timeout=1.0)) as conn:
                canonical = _is_canonical_v6(conn)
        else:
            uri = target.resolve().as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as conn:
                canonical = _is_canonical_v6(conn)
    except sqlite3.DatabaseError as error:
        raise FileExistsError("The recording destination is not a valid Evidattice schema 6 database") from error
    if not canonical:
        raise FileExistsError("The recording destination is not a valid Evidattice schema 6 database")
    return target


class _ScenarioProxy:
    """Explicit test-facing fixture for staging host observations onto reports."""

    def __init__(self, sink: list[dict[str, Any]] | None) -> None:
        self._sink = sink

    def _stage(self, kind: str, payload: Any, facts: dict[str, Any]) -> None:
        if self._sink is None:
            return
        try:
            frozen_facts = freeze(facts)
            staged_payload: Any = MISSING
            if payload is not MISSING:
                staged_payload = normalize_local_payload(payload)
                if staged_payload is MISSING:
                    if kind == "host.measurement":
                        _logger.warning("Evidattice could not stage pytest observation %r.", kind)
                        return
                    _logger.warning("Evidattice omitted unserializable payload for pytest observation %r.", kind)
            entry: dict[str, Any] = {
                "kind": kind,
                "has_payload": staged_payload is not MISSING,
                "facts": frozen_facts,
            }
            if staged_payload is not MISSING:
                entry["payload"] = staged_payload
            self._sink.append(entry)
        except Exception:
            _logger.warning("Evidattice could not stage pytest observation %r.", kind)

    @contextmanager
    def operation(self, name: str, payload: Any = MISSING) -> Iterator[None]:
        validate_control(name, "operation name", nonempty=True)
        if self._sink is None:
            yield
            return
        started = time.monotonic_ns()
        state, error_type = "ok", None
        try:
            yield
        except BaseException as error:
            error_type = _bounded_control(type(error).__qualname__)
            state = ("timeout" if isinstance(error, TimeoutError)
                     else "cancelled" if isinstance(error, asyncio.CancelledError) else "error")
            raise
        finally:
            facts: dict[str, Any] = {
                "name": name, "state": state, "duration_ms": max(0.0, (time.monotonic_ns() - started) / 1_000_000),
            }
            if error_type is not None:
                facts["error_type"] = error_type
            self._stage("host.operation", payload, facts)

    def observe_call(self, name: str, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        with self.operation(name):
            return fn(*args, **kwargs)

    def measure(self, name: str, value: Any = MISSING, *, unit: str | None = None,
                value_type: str | None = None, state: _MeasurementState = "present",
                reason: str | None = None) -> None:
        validate_control(name, "measurement name", nonempty=True)
        choice(state, _MEASUREMENT_STATES, "measurement state")
        validate_control(unit, "unit", nullable=True)
        validate_control(value_type, "value_type", nullable=True)
        validate_control(reason, "reason", nullable=True)
        payload, resolved_type = value, value_type
        if isinstance(value, Decimal):
            payload = canonical_decimal(value)
            if resolved_type is None:
                resolved_type = "decimal"
        elif isinstance(value, float) and not math.isfinite(value):
            raise ValueError("measurement value must be finite")
        if self._sink is None:
            return
        facts: dict[str, Any] = {"name": name, "state": state}
        for key, val in (("unit", unit), ("value_type", resolved_type), ("reason", reason)):
            if val is not None:
                facts[key] = val
        self._stage("host.measurement", payload, facts)

    def check(self, name: str, state: _CheckState = "pass", *,
              reason: str | None = None, payload: Any = MISSING) -> None:
        validate_control(name, "check name", nonempty=True)
        choice(state, _CHECK_STATES, "check state")
        validate_control(reason, "reason", nullable=True)
        if self._sink is None:
            return
        facts: dict[str, Any] = {"name": name, "state": state}
        if reason is not None:
            facts["reason"] = reason
        self._stage("host.check", payload, facts)


class _WorkerStager:
    """Drain staged fixture events onto report.user_properties with zero disk I/O."""

    @_hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call: pytest.CallInfo[Any]):
        report = (yield).get_result()
        staged = getattr(item, "_evidattice_staged", None)
        if staged:
            report.user_properties.append((_EVENTS_PROPERTY, list(staged)))
            staged.clear()


@dataclass
class _Attempt:
    scope: CaptureScope | None
    failed: bool = False
    skipped: bool = False
    is_rerun: bool = False


class _ControllerRecorder:
    """Single controller-owned Recorder ingesting serial and xdist test reports."""

    def __init__(
        self,
        recorder: Recorder | None = None,
        *,
        recorder_factory: Callable[[], Recorder] | None = None,
    ) -> None:
        if (recorder is None) == (recorder_factory is None):
            raise ValueError("Specify exactly one of recorder or recorder_factory")
        self._recorder: Recorder | None = recorder
        self._recorder_factory = recorder_factory
        self._buffered: list[tuple[Any, ...]] = []
        self._active: dict[tuple[str, str], _Attempt] = {}
        self._attempts: dict[str, int] = {}
        self._closed = False

    def _wait_for_capacity(self, recorder: Recorder) -> None:
        if not recorder._in_creator_process():
            return
        raw: Any = recorder
        item_hwm = max(1, raw._limits["ordinary_items"] // 2)
        byte_hwm = max(1, raw._limits["ordinary_bytes"] // 2)
        deadline = time.monotonic() + 30.0
        with recorder._condition:
            while (
                recorder._state == "accepting"
                and raw._ordinary_slots > 0
                and (raw._ordinary_slots >= item_hwm or raw._ordinary_bytes >= byte_hwm)
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                recorder._condition.wait(min(0.25, remaining))

    def _start_attempt(self, recorder: Recorder, worker_id: str, nodeid: str) -> _Attempt:
        attempt_index = self._attempts.get(nodeid, 0)
        self._attempts[nodeid] = attempt_index + 1
        safe_nodeid = nodeid.encode("utf-8", errors="replace").decode("utf-8")
        safe_worker = worker_id.encode("utf-8", errors="replace").decode("utf-8")
        self._wait_for_capacity(recorder)
        receipt = recorder._enter_turn(
            safe_nodeid, None, {"worker": safe_worker}, _bounded_control(safe_nodeid), attempt_index,
        )
        scope = recorder._issue_scope(receipt.turn_id, None) if receipt.status == "accepted" else None
        return _Attempt(scope=scope)

    def _replay_staged(self, recorder: Recorder, scope: CaptureScope, user_properties: Sequence[Any]) -> None:
        for prop_name, value in user_properties:
            if prop_name != _EVENTS_PROPERTY or not isinstance(value, (list, tuple)):
                continue
            for entry in value:
                if isinstance(entry, dict):
                    kind = entry.get("kind")
                    if kind == "host.operation" or kind == "host.measurement" or kind == "host.check":
                        payload = entry.get("payload", MISSING) if entry.get("has_payload") else MISSING
                        self._wait_for_capacity(recorder)
                        recorder.observe(kind, scope=scope, payload=payload, facts=entry.get("facts"))

    def _record_phase(self, recorder: Recorder, attempt: _Attempt, when: str, outcome: str, duration: float) -> None:
        duration_ms = max(0.0, duration * 1000.0)
        if outcome == "rerun":
            attempt.is_rerun = True
            if attempt.scope is not None:
                self._wait_for_capacity(recorder)
                recorder.observe("host.operation", scope=attempt.scope, facts={
                    "name": f"pytest.{when}", "state": "skip", "rerun": True, "duration_ms": duration_ms,
                })
            return
        attempt.failed = attempt.failed or outcome == "failed"
        attempt.skipped = attempt.skipped or outcome == "skipped"
        if (when == "call" or outcome in ("failed", "skipped")) and attempt.scope is not None:
            state = _PHASE_STATES.get(outcome)
            if state is not None:
                self._wait_for_capacity(recorder)
                recorder.observe("host.operation", scope=attempt.scope, facts={
                    "name": f"pytest.{when}", "state": state, "duration_ms": duration_ms,
                })

    def _finish_attempt(self, recorder: Recorder, key: tuple[str, str], attempt: _Attempt, *,
                        outcome: str | None = None) -> None:
        self._active.pop(key, None)
        if attempt.scope is None:
            return
        host_outcome = ("rerun" if (attempt.is_rerun or outcome == "rerun")
                        else "failed" if attempt.failed else "skipped" if attempt.skipped else "passed")
        self._wait_for_capacity(recorder)
        recorder._exit_turn(attempt.scope, host_outcome)

    def _process_report(
        self,
        worker_id: str,
        nodeid: str,
        when: str,
        outcome: str,
        duration: float,
        user_properties: Sequence[Any],
    ) -> None:
        recorder = self._recorder
        if recorder is None:
            return
        try:
            key = (worker_id, nodeid)
            attempt = self._active.get(key)
            if when == "setup" or attempt is None:
                if attempt is not None:
                    self._finish_attempt(recorder, key, attempt)
                attempt = self._start_attempt(recorder, worker_id, nodeid)
                self._active[key] = attempt
            if attempt.scope is not None:
                self._replay_staged(recorder, attempt.scope, user_properties)
            self._record_phase(recorder, attempt, when, outcome, duration)
            if when == "teardown":
                self._finish_attempt(recorder, key, attempt, outcome=outcome)
        except Exception:
            _logger.warning("Evidattice could not record pytest report for %s.", nodeid)

    def _process_nodedown(self, worker_id: str) -> None:
        recorder = self._recorder
        if recorder is None:
            return
        for key in [item for item in self._active if item[0] == worker_id]:
            self._active.pop(key, None)
        with recorder._condition:
            recorder._mark_loss(None)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if self._closed or report.when not in _PHASES:
            return
        try:
            worker_id = _worker_id(getattr(report, "node", None))
            nodeid = report.nodeid
            when = report.when
            outcome = report.outcome
            duration = float(getattr(report, "duration", 0.0) or 0.0)
            user_properties = list(getattr(report, "user_properties", ()))
        except Exception:
            _logger.warning("Evidattice could not record pytest report for %s.", getattr(report, "nodeid", "<unknown>"))
            return
        if self._recorder is None:
            self._buffered.append(("report", worker_id, nodeid, when, outcome, duration, user_properties))
            return
        self._process_report(worker_id, nodeid, when, outcome, duration, user_properties)

    @_hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: Any) -> None:
        if self._closed or error is None:
            return
        worker_id = _worker_id(node)
        if self._recorder is None:
            self._buffered.append(("nodedown", worker_id))
            return
        self._process_nodedown(worker_id)

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._recorder is None and self._recorder_factory is not None:
            try:
                self._recorder = self._recorder_factory()
            except Exception:
                self._buffered.clear()
                _logger.warning("Evidattice could not open the pytest recording.")
                return
            buffered = self._buffered
            self._buffered = []
            for event in buffered:
                if event[0] == "report":
                    self._process_report(*event[1:])
                elif event[0] == "nodedown":
                    self._process_nodedown(event[1])
        self._active.clear()
        if self._recorder is not None:
            try:
                self._recorder.close(timeout=30.0)
            except Exception:
                _logger.warning("Evidattice could not close the pytest recording.")


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.getgroup("evidattice").addoption(
        "--evidattice-recording", metavar="PATH", default=None,
        help="append pytest run evidence to one portable SQLite recording",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "evidattice: mark a test with Evidattice recording metadata")
    raw_path = config.getoption("evidattice_recording")
    if raw_path is None:
        return
    stager = _WorkerStager()
    if hasattr(config, "workerinput"):
        config.pluginmanager.register(stager, "evidattice.pytest_scope.worker")
        return
    try:
        target = _preflight_recording_target(raw_path)
    except (OSError, ValueError, RecorderError, sqlite3.Error) as error:
        raise pytest.UsageError(f"Evidattice could not open recording: {error}") from error
    controller = _ControllerRecorder(
        recorder_factory=lambda: Recorder(
            target,
            capture="content",
            coverage={"producers": {"model": None, "host": "evidattice.pytest", "mcp": None}},
            environment={"runner": "pytest"},
            limits={"ordinary_items": 4096, "batch_items": 256},
            mode="append",
        )
    )
    config.add_cleanup(controller.close)
    config.pluginmanager.register(stager, "evidattice.pytest_scope.worker")
    config.pluginmanager.register(controller, "evidattice.pytest_scope.controller")


@_fixture
def evidattice_scenario(request: pytest.FixtureRequest) -> _ScenarioProxy:
    if request.config.getoption("evidattice_recording", default=None) is None:
        return _ScenarioProxy(None)
    sink = getattr(request.node, "_evidattice_staged", None)
    if sink is None:
        sink = []
        request.node._evidattice_staged = sink
    return _ScenarioProxy(sink)
