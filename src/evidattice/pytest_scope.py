"""Controller-only pytest11 plugin writing canonical Schema v6 recordings."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
import logging
import sqlite3
import time
from typing import Any

import pytest

from ._recorder import Recorder
from ._storage import resolve_recording_path
from ._types import CaptureScope, RecorderError
from ._values import MISSING, freeze

__all__ = ["evidattice_scenario"]

_logger = logging.getLogger(__name__)
_PHASES = ("setup", "call", "teardown")
_PHASE_STATES = {"passed": "ok", "failed": "error", "skipped": "skip"}
_EVENTS_PROPERTY = "_evidattice_events"


def _canonical_decimal(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("decimal measurement must be finite")
    if value.is_zero():
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _worker_id(node: Any) -> str:
    return getattr(getattr(node, "gateway", None), "id", None) or "controller"


def _bounded_control(text: str) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) > 256:
        encoded = encoded[:256]
    return encoded.decode("utf-8", errors="ignore")


class _ScenarioProxy:
    """Explicit test-facing fixture for staging host observations onto reports."""

    def __init__(self, sink: list[dict[str, Any]] | None) -> None:
        self._sink = sink

    def _stage(self, kind: str, payload: Any, facts: dict[str, Any]) -> None:
        if self._sink is None:
            return
        try:
            entry: dict[str, Any] = {"kind": kind, "has_payload": payload is not MISSING, "facts": freeze(facts)}
            if payload is not MISSING:
                entry["payload"] = freeze(payload)
            self._sink.append(entry)
        except Exception:
            _logger.warning("Evidattice could not stage pytest observation %r.", kind)

    @contextmanager
    def operation(self, name: str, payload: Any = MISSING) -> Iterator[None]:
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
                value_type: str | None = None, state: str = "present", reason: str | None = None) -> None:
        if self._sink is None:
            return
        payload, resolved_type = value, value_type
        if isinstance(value, Decimal):
            try:
                payload = _canonical_decimal(value)
            except Exception:
                _logger.warning("Evidattice could not encode decimal measurement %r.", name)
                return
            if resolved_type is None:
                resolved_type = "decimal"
        facts: dict[str, Any] = {"name": name, "state": state}
        for key, val in (("unit", unit), ("value_type", resolved_type), ("reason", reason)):
            if val is not None:
                facts[key] = val
        self._stage("host.measurement", payload, facts)

    def check(self, name: str, state: str = "pass", *, reason: str | None = None, payload: Any = MISSING) -> None:
        if self._sink is None:
            return
        facts: dict[str, Any] = {"name": name, "state": state}
        if reason is not None:
            facts["reason"] = reason
        self._stage("host.check", payload, facts)


class _WorkerStager:
    """Drain staged fixture events onto report.user_properties with zero disk I/O."""

    @pytest.hookimpl(hookwrapper=True)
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

    def __init__(self, recorder: Recorder) -> None:
        self._recorder = recorder
        self._active: dict[tuple[str, str], _Attempt] = {}
        self._attempts: dict[str, int] = {}
        self._closed = False

    def _start_attempt(self, worker_id: str, nodeid: str) -> _Attempt:
        attempt_index = self._attempts.get(nodeid, 0)
        self._attempts[nodeid] = attempt_index + 1
        safe_nodeid = nodeid.encode("utf-8", errors="replace").decode("utf-8")
        safe_worker = worker_id.encode("utf-8", errors="replace").decode("utf-8")
        receipt = self._recorder._enter_turn(
            safe_nodeid, None, {"worker": safe_worker}, _bounded_control(safe_nodeid), attempt_index,
        )
        scope = self._recorder._issue_scope(receipt.turn_id, None) if receipt.status == "accepted" else None
        return _Attempt(scope=scope)

    def _replay_staged(self, scope: CaptureScope, report: pytest.TestReport) -> None:
        for prop_name, value in getattr(report, "user_properties", ()):
            if prop_name != _EVENTS_PROPERTY or not isinstance(value, (list, tuple)):
                continue
            for entry in value:
                if isinstance(entry, dict):
                    kind = entry.get("kind")
                    if kind == "host.operation" or kind == "host.measurement" or kind == "host.check":
                        payload = entry.get("payload", MISSING) if entry.get("has_payload") else MISSING
                        self._recorder.observe(kind, scope=scope, payload=payload, facts=entry.get("facts"))

    def _record_phase(self, attempt: _Attempt, report: pytest.TestReport) -> None:
        outcome = report.outcome
        duration_ms = max(0.0, float(getattr(report, "duration", 0.0) or 0.0) * 1000.0)
        if outcome == "rerun":
            attempt.is_rerun = True
            if attempt.scope is not None:
                self._recorder.observe("host.operation", scope=attempt.scope, facts={
                    "name": f"pytest.{report.when}", "state": "skip", "rerun": True, "duration_ms": duration_ms,
                })
            return
        attempt.failed = attempt.failed or outcome == "failed"
        attempt.skipped = attempt.skipped or outcome == "skipped"
        if (report.when == "call" or outcome in ("failed", "skipped")) and attempt.scope is not None:
            state = _PHASE_STATES.get(outcome)
            if state is not None:
                self._recorder.observe("host.operation", scope=attempt.scope, facts={
                    "name": f"pytest.{report.when}", "state": state, "duration_ms": duration_ms,
                })

    def _finish_attempt(self, key: tuple[str, str], attempt: _Attempt, *, outcome: str | None = None) -> None:
        self._active.pop(key, None)
        if attempt.scope is None:
            return
        host_outcome = ("rerun" if (attempt.is_rerun or outcome == "rerun")
                        else "failed" if attempt.failed else "skipped" if attempt.skipped else "passed")
        self._recorder._exit_turn(attempt.scope, host_outcome)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if self._closed or report.when not in _PHASES:
            return
        try:
            worker_id = _worker_id(getattr(report, "node", None))
            key = (worker_id, report.nodeid)
            attempt = self._active.get(key)
            if report.when == "setup" or attempt is None:
                if attempt is not None:
                    self._finish_attempt(key, attempt)
                attempt = self._start_attempt(worker_id, report.nodeid)
                self._active[key] = attempt
            if attempt.scope is not None:
                self._replay_staged(attempt.scope, report)
            self._record_phase(attempt, report)
            if report.when == "teardown":
                self._finish_attempt(key, attempt, outcome=report.outcome)
        except Exception:
            _logger.warning("Evidattice could not record pytest report for %s.", report.nodeid)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any, error: Any) -> None:
        if self._closed or error is None:
            return
        worker_id = _worker_id(node)
        for key in [item for item in self._active if item[0] == worker_id]:
            self._active.pop(key, None)
        with self._recorder._condition:
            self._recorder._mark_loss(None)

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._active.clear()
        try:
            self._recorder.close()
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
        recorder = Recorder(
            resolve_recording_path(raw_path), capture="content",
            coverage={"producers": {"model": None, "host": "evidattice.pytest", "mcp": None}},
            environment={"runner": "pytest"}, mode="append",
        )
    except (OSError, ValueError, RecorderError, sqlite3.Error) as error:
        raise pytest.UsageError(f"Evidattice could not open recording: {error}") from error
    controller = _ControllerRecorder(recorder)
    config.add_cleanup(controller.close)
    config.pluginmanager.register(stager, "evidattice.pytest_scope.worker")
    config.pluginmanager.register(controller, "evidattice.pytest_scope.controller")


@pytest.fixture
def evidattice_scenario(request: pytest.FixtureRequest) -> _ScenarioProxy:
    if request.config.getoption("evidattice_recording", default=None) is None:
        return _ScenarioProxy(None)
    sink = getattr(request.node, "_evidattice_staged", None)
    if sink is None:
        sink = []
        request.node._evidattice_staged = sink
    return _ScenarioProxy(sink)
