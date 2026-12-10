"""Opt-in behavior capture for a single pytest process.

Run pytest with `-p evidattice.pytest_scope --evidattice-recording PATH`
and optionally `--evidattice-build ID`. Capture points can use
`current_scenario()` and the ordinary BehaviorRecorder scenario API.
Only the phase and outcome of a native pytest report are recorded.

The optional ``evidattice`` marker accepts a stable ``scenario`` and
``version``, ``rename_from`` for an approved previous node ID, and
``params`` mapping parameter names to approved labels. An omitted version
defaults to ``"1"``. An unusable explicit version gets a fresh local version.
Mappings from separate markers can cover disjoint parameter axes. An
incomplete mapping stays local. Parameter values and pytest's generated
parameter IDs are never saved by the plugin.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import logging
import os
import re
import sqlite3
from uuid import uuid4

import pytest

from .behavior import BehaviorObservation, BehaviorRecorder, _EVENT_PHASE, _Scenario

__all__ = ["bind_scope", "capture_scope", "current_scenario"]
_logger = logging.getLogger(__name__)
_PHASES = ("setup", "call", "teardown")
_OUTCOMES = ("passed", "failed", "skipped")
_MARKER = "evidattice"
_LABEL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/-]{0,159}")
_NODE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*(?:::[A-Za-z0-9_][A-Za-z0-9_.-]*)+")
_CAPTURE_ERRORS = (OSError, RuntimeError, sqlite3.Error, ValueError)


@dataclass(eq=False, slots=True)
class _Lifetime:
    scenario: _Scenario
    manager: AbstractContextManager[_Scenario]
    pid: int
    active: bool = True


@dataclass(frozen=True, slots=True)
class _Token:
    scope: _Lifetime
    phase: str | None = None


_binding: ContextVar[_Token | None] = ContextVar("evidattice_pytest_scope", default=None)


def capture_scope() -> _Token | None:
    """Return a live scope token for explicit transfer to another thread."""
    token = _binding.get()
    if token is not None and token.scope.active and token.scope.pid == os.getpid():
        return token
    return None


def current_scenario() -> _Scenario | None:
    """Return the bound scenario, if recording is active in this context."""
    token = capture_scope()
    return token.scope.scenario if token is not None else None


@contextmanager
def bind_scope(token: _Token | None) -> Iterator[None]:
    """Bind a token with its capture phase, then restore the previous context.

    A missing, expired or foreign-process token leaves this binding unscoped.
    """
    if token is not None and not isinstance(token, _Token):
        raise TypeError("bind_scope requires a token from capture_scope() or None")
    binding = _binding.set(token)
    live = capture_scope()
    phase = _EVENT_PHASE.set(
        (live.scope.scenario, live.phase) if live is not None and live.phase is not None else None
    )
    try:
        yield
    finally:
        _EVENT_PHASE.reset(phase)
        _binding.reset(binding)


def _with_phase(phase: str) -> AbstractContextManager[None]:
    current = capture_scope()
    return bind_scope(_Token(current.scope, phase) if current is not None else None)


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("evidattice")
    group.addoption("--evidattice-recording", metavar="PATH", help="write one new behavior recording")
    group.addoption("--evidattice-build", metavar="ID", default="local", help="build ID for the behavior recording")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "evidattice(scenario=None, version='1', rename_from=None, params=None): approved behavior identity and aliases",
    )
    path = config.getoption("evidattice_recording")
    if path is None:
        return
    distributed = config.getoption("dist", default="no") != "no" and config.getoption("tx", default=())
    if distributed or hasattr(config, "workerinput") or config.getoption("numprocesses", default=0):
        raise pytest.UsageError("Evidattice recording requires a single pytest process.")
    try:
        recorder = BehaviorRecorder(path, build_id=config.getoption("evidattice_build"))
    except _CAPTURE_ERRORS as error:
        raise pytest.UsageError("Evidattice could not open the requested behavior recording.") from error
    capture = _PytestCapture(recorder)
    config.add_cleanup(capture.close)
    config.pluginmanager.register(capture, "evidattice.pytest_scope.capture")


class _PytestCapture:
    def __init__(self, recorder: BehaviorRecorder):
        self._recorder = recorder
        self._scopes: dict[_Lifetime, None] = {}

    def _scope(self, identity, *, version="1", conditions) -> _Lifetime | None:
        manager = self._recorder.scenario(identity, version=version, conditions=conditions)
        try:
            scenario = manager.__enter__()
        except _CAPTURE_ERRORS:
            _logger.warning("Evidattice could not open a pytest recording scope.")
            return None
        scope = _Lifetime(scenario, manager, os.getpid())
        self._scopes[scope] = None
        return scope

    def _finish(self, scope: _Lifetime | None) -> None:
        if scope is not None and scope.active:
            scope.active = False
            del self._scopes[scope]
            try:
                scope.manager.__exit__(None, None, None)
            except _CAPTURE_ERRORS:
                _logger.warning("Evidattice could not finish a pytest recording scope.")

    def close(self) -> None:
        try:
            for scope in reversed(tuple(self._scopes)):
                self._finish(scope)
            self._recorder.close()
        except _CAPTURE_ERRORS:
            _logger.warning("Evidattice could not close the behavior recording.")

    def _safe(self, value, pattern):
        return (type(value) is str and len(value) <= 256 and pattern.fullmatch(value) is not None
                and not self._recorder._retention.is_private(value))

    def _parameter_labels(self, mappings, names):
        if not mappings:
            return {}
        aliases = mappings[-1]
        # Preserve marker precedence when the effective mapping covers the item.
        if not isinstance(aliases, dict) or aliases.keys() != names:
            aliases = {}
            for mapping in mappings:
                if not isinstance(mapping, dict) or not aliases.keys().isdisjoint(mapping):
                    return {}
                aliases.update(mapping)
        if aliases.keys() == names and all(
            self._safe(key, _LABEL) and self._safe(value, _LABEL) for key, value in aliases.items()
        ):
            return dict(sorted(aliases.items()))
        return {}

    def _identity(self, item: pytest.Item):
        options = {}
        parameter_mappings = []
        for node in reversed(list(item.iter_parents())):
            for marker in node.own_markers:
                if marker.name == _MARKER:
                    options.update(marker.kwargs)
                    if "params" in marker.kwargs:
                        parameter_mappings.append(marker.kwargs["params"])

        parameters = getattr(getattr(item, "callspec", None), "params", {})
        # The suffix can contain a string representation of arbitrary fixture
        # data. Read neither that suffix nor parameter values into the recording.
        inferred = item.nodeid.partition("[")[0] if parameters else item.nodeid
        scenario = options.get("scenario")
        renamed = options.get("rename_from")
        version = options.get("version", "1")
        conditions = {"scope": "test", "parameters": {}}
        try:
            self._recorder._retention.control(version, "scenario version", nonempty=True)
        except ValueError:
            version = f"pytest.local::{uuid4().hex}"
            conditions["local_version"] = True

        if self._safe(scenario, _LABEL):
            identity, basis = scenario, "explicit"
        elif self._safe(renamed, _NODE):
            identity, basis = renamed, "approved_rename"
        elif self._safe(inferred, _NODE):
            identity, basis = inferred, "inferred_identity"
        else:
            identity, basis = f"pytest.local::{uuid4().hex}", "local_identity"

        if parameters:
            labels = self._parameter_labels(parameter_mappings, parameters.keys())
            mapped = {**conditions, "parameters": labels}
            if labels and self._recorder._retention.conditions(mapped) == mapped:
                conditions = mapped
            else:
                # Missing or unretained labels cannot establish comparable input conditions.
                conditions.update(parameter_mapping="unmapped", local_parameter_key=uuid4().hex)
        return identity, version, conditions, basis

    def _native_event(self, scenario: _Scenario, kind: str) -> None:
        try:
            scenario._record_source_event(
                "pytest", "lifecycle", kind, 1, "pytest", "declared", "test_reported",
                BehaviorObservation(kind), defer=False,
            )
        except _CAPTURE_ERRORS:
            _logger.warning("Evidattice could not store a pytest lifecycle observation.")

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item):
        identity, version, conditions, basis = self._identity(item)
        scope = self._scope(identity, version=version, conditions=conditions)
        try:
            with bind_scope(_Token(scope) if scope is not None else None):
                if scope is not None:
                    self._native_event(scope.scenario, f"pytest.identity.{basis}")
                return (yield)
        finally:
            self._finish(scope)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_setup(self):
        with _with_phase("setup"):
            return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_call(self):
        with _with_phase("call"):
            return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self):
        with _with_phase("teardown"):
            return (yield)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_makereport(self):
        report = yield
        scenario = current_scenario()
        if scenario is not None and report.when in _PHASES and report.outcome in _OUTCOMES:
            with _with_phase(report.when):
                self._native_event(scenario, f"pytest.{report.when}.{report.outcome}")
        return report

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef, request):
        if request.scope == "function":
            return (yield)

        name = fixturedef.argname if self._safe(fixturedef.argname, _LABEL) else "fixture"
        scope = self._scope(
            f"pytest.fixture::{request.scope}::{name}",
            conditions={"scope": "fixture", "fixture_scope": request.scope},
        )
        add_finalizer = request.addfinalizer
        original_override = vars(request).get("addfinalizer")

        def scoped_finalizer(finalizer):
            # Pytest uses this same request method for yield fixtures. Wrapping
            # registrations also covers callbacks added after setup and when a
            # shared fixture is replaced during a later test's setup.
            def invoke():
                with bind_scope(_Token(scope, "teardown") if scope is not None else None):
                    return finalizer()

            add_finalizer(invoke)

        def finish():
            if request.addfinalizer is scoped_finalizer:
                if original_override is None:
                    del request.addfinalizer
                else:
                    request.addfinalizer = original_override
            self._finish(scope)

        add_finalizer(finish)
        request.addfinalizer = scoped_finalizer
        with bind_scope(_Token(scope, "setup") if scope is not None else None):
            return (yield)
