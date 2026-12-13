"""Opt-in behavior capture for pytest 9.2.

Use ``-p evidattice.pytest_scope --evidattice-recording=PATH`` for a
single portable SQLite file. Supply ``--evidattice-inventory=required.json``
to write ``PATH.start.json`` and ``PATH.final.json``. The joined inventory
option preserves pytest's detected test root when the inventory lives
outside the suite. With xdist 3.8 local
workers, use ``-n N --dist load`` with both options. PATH is then a
manifest anchor and each process owns a separate SQLite recording beside
it. For an unfamiliar scheduler, the controller attributes worker reports
that agree with reconciled collection and leaves unverified dispatches
unknown. Unsupported transports leave sources unknown. Native
rerunfailures 16.7 reports retain both the original and published outcomes.

Inventory schema 1 contains ``required`` entries with ``scenario``,
``version``, ``variant`` (approved labels by axis), ``min_attempts``,
``sources`` (slot, profile, optional source_id/kind observations), and
``allow_na`` (applicable skipped or deselected exceptions). Entries
``"skipped"`` and ``"deselected"`` are blanket permissions. To permit a
specific skip, use ``{"outcome": "skipped", "condition": "maintenance"}``
and wrap the corresponding native ``pytest.skip(reason)`` call in
``with skip_condition("maintenance"):``. The label must be a safe
identifier. The emitted skip and its portable attempt witness must
agree on the label. Pytest still reports its reason natively and the
reason is never captured. An executed call still needs its required
evidence when teardown skips. Slot "attempt" with profile "pytest" requires
the recording of each qualifying attempt.
Declare separately arriving slots in ``late_sources``. Reopen with
``reconcile_manifests(start_path, final_path, inventory_path=..., receipt_paths=...)``
to recheck portable sources against the independent inventory. A receipt
has ``schema: 1``, ``kind: "pytest-source-receipt"``, the start document's
``manifest_id``, and a ``sources`` array of descriptors produced by
``snapshot_source(recording, slot=..., profile=...)``. For a side recording,
call ``bind_source(recording, slot=..., execution_id=...)`` after closing
the side file, while its owning attempt is still active. Use the returned
descriptor in the receipt, which may arrive after the suite finishes.
Keep the recording beside the receipt. This credits the exact source-local
execution to its witnessed pytest attempt even if their scenario names
differ. A completed
controller document can report unknown evidence. A missing document or
recording cannot establish coverage.

For a legacy MCP companion, list the authorized slot strings in the
required case's optional ``mcp_slots``. In the fixture or harness, use
``with authorize_mcp_turn(recorder.turn(...), slot=...) as (turn, authorization)``
around the existing native turn. Close the legacy file beside the pytest
recording, then call ``bind_mcp_turn(path, authorization=authorization)``
inside the same live attempt. Use a neutral basename with ASCII letters,
digits, dots, underscores or hyphens, starting with a letter or digit.
Choose a filename independent of the pytest item ID and parameter values.
The collector checks native parameter text and IDs case-insensitively,
including underlying text from string-valued enums. It declines matches
that occupy whole filename components separated by dots, underscores or
hyphens. For other overlaps, including inside the extension, binding
verifies the closed recording and creates a neutral sibling hard link.
A companion bundle uses the path returned by binding. Keep the referenced
file beside its manifests. Reopen ``PATH.companion.json`` with
``reconcile_companion(start_path, final_path, companion_path, inventory_path=...)``.
The companion describes exact turn ownership. ``mcp_slots`` only authorizes
capture. To require coverage, also put the concrete slot with ``profile: "mcp"``
in the same case's ``sources``. Optional ``source_id`` and ``kind`` observations
must all occur in a single authorized turn. Authorization works in serial and on
supported local pytest-xdist workers. The native turn runs with capture off.

Capture points use ``current_scenario()`` and the ordinary BehaviorRecorder
scenario API. Capture a live token before dispatch and use ``bind_scope(token)``
inside the destination. Submit each thread via a new
``pool.submit(copy_context().run, scoped_callable, token)``. Create each
asyncio task in a fresh context (verified with pytest-asyncio 1.5).
Cancel or join work within its owner when possible. Expired tokens and
inherited recorders cannot attribute work to a later test or another process.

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
from dataclasses import dataclass, field
from enum import Enum
import logging
import os
from pathlib import Path
import re
from secrets import choice
import sqlite3
from string import ascii_lowercase, digits
from threading import Lock
from uuid import uuid4

import pytest

from ._behavior_retention import BehaviorRetention
from ._pytest_inventory import (
    InventoryManifest, _MCP_TURN_BINDING, _SOURCE_BINDING, _mcp_file_name, _mcp_owner_binding_id,
    _skip_condition, _skip_condition_kind, _skipped_before_teardown, _source_binding_id,
    reconcile_companion, reconcile_manifests,
    snapshot_mcp_turn, snapshot_source,
)
from ._recorder import _ScopeContext
from .behavior import BehaviorObservation, BehaviorRecorder, _EVENT_PHASE, _Scenario

__all__ = [
    "authorize_mcp_turn", "bind_mcp_turn", "bind_scope", "bind_source", "capture_scope",
    "current_scenario", "reconcile_companion", "reconcile_manifests", "skip_condition", "snapshot_source",
]
_logger = logging.getLogger(__name__)
_PHASES = ("setup", "call", "teardown")
_OUTCOMES = ("passed", "failed", "skipped")
_REPORT_OUTCOMES = (*_OUTCOMES, "rerun")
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
    source_slot: str | None = None
    side_slots: frozenset[tuple[str, str]] = frozenset()
    mcp_slots: frozenset[str] = frozenset()
    mcp_directory: Path | None = None
    mcp_owner: _McpOwner | None = None
    mcp_private_parts: tuple[str, ...] = field(default=(), repr=False)
    mcp_lock: Lock = field(default_factory=Lock)
    mcp_turns: dict[_McpTurn, dict | None] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _McpOwner:
    suite_run_id: str
    logical_slot: str
    attempt_id: str


@dataclass(eq=False, frozen=True, slots=True)
class _McpTurn:
    owner: _Lifetime
    execution: _McpOwner
    slot: str
    path: Path = field(repr=False)
    file_id: tuple[int, int]
    run_id: str
    turn_id: str
    needs_alias: bool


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


def bind_source(path, *, slot: str, execution_id: str, profile: str = "pytest") -> dict | None:
    """Witness a finalized side execution from its live, authorized owning attempt.

    Return a descriptor for the receipt, or None when capture, authorization or
    a verified recording is unavailable. The descriptor can be delivered later.
    """
    token = capture_scope()
    if token is None or any(type(value) is not str for value in (slot, profile, execution_id)):
        return None
    scope = token.scope
    slot = scope.source_slot if slot == "attempt" else slot
    if (slot, profile) not in scope.side_slots:
        return None
    try:
        source = snapshot_source(path, slot=slot, profile=profile, execution_id=execution_id)
        if not scope.active:
            return None
        scope.scenario._record_source_event(
            "pytest", "lifecycle", _SOURCE_BINDING, 1, "pytest", "declared", "test_reported",
            BehaviorObservation(_source_binding_id(source, execution_id)), defer=False,
        )
    except _CAPTURE_ERRORS:
        _logger.warning("Evidattice could not bind the pytest side recording.")
        return None
    return source


def _mcp_private_parts(item):
    callspec = getattr(item, "callspec", None)
    if callspec is None:
        return ()
    parts = list(callspec._idlist)
    for value in callspec.params.values():
        if issubclass(type(value), str):
            parts.append(str.__str__(value))
        elif issubclass(type(value), Enum):
            # The base dictionary descriptor avoids invoking member access hooks.
            member_value = Enum.__dict__["__dict__"].__get__(value).get("_value_")
            if issubclass(type(member_value), str):
                parts.append(str.__str__(member_value))
        elif type(value) is bytes:
            parts.append(value.decode("ascii", errors="ignore"))
        elif type(value) in (bool, float) or (type(value) is int and value.bit_length() < 534):
            parts.append(str(value))
    return tuple(part.casefold() for part in parts if part.strip("._-"))


def _mcp_filename_has_private_part(name, private_parts):
    folded = name.casefold()
    separators = "._-"
    for part in private_parts:
        private = part.casefold()
        if not private.strip(separators):
            continue
        start = folded.find(private)
        while start >= 0:
            end = start + len(private)
            starts_component = start == 0 or folded[start - 1] in separators or private[0] in separators
            ends_component = end == len(folded) or folded[end] in separators or private[-1] in separators
            if starts_component and ends_component:
                return True
            start = folded.find(private, start + 1)
    return False


def _link_mcp_alias(path, private_parts):
    alphabet = "".join(character for character in ascii_lowercase + digits if character not in private_parts)
    if not alphabet:
        raise ValueError("no neutral MCP filename characters available")
    suffix = next(suffix for suffix in (".sqlite", ".db", "") if not any(part in suffix for part in private_parts))
    for _ in range(32):
        name = "".join(choice(alphabet) for _ in range(24)) + suffix
        if any(part in name for part in private_parts):
            continue
        alias = path.with_name(name)
        try:
            os.link(path, alias, follow_symlinks=False)
        except FileExistsError:
            continue
        return alias
    raise ValueError("could not reserve a neutral MCP filename")


@contextmanager
def authorize_mcp_turn(turn, *, slot: str) -> Iterator[tuple[_ScopeContext, _McpTurn | None]]:
    """Enter a native Recorder.turn() and authorize its new turn for the live test."""
    token = capture_scope()
    with turn as opened:
        authorization = None
        if (token is not None and type(slot) is str and slot in token.scope.mcp_slots
                and type(opened) is _ScopeContext and opened.kind == "turn"
                and opened.receipt.status == "accepted"):
            scope = token.scope
            try:
                path = opened.recorder._path
                name = _mcp_file_name(path.name)
                path = path.parent.resolve(strict=True) / name
                if (path.parent == scope.mcp_directory and not path.is_symlink()
                        and not _mcp_filename_has_private_part(name, scope.mcp_private_parts)):
                    file_info = path.stat()
                    native = opened.scope
                    with scope.mcp_lock:
                        if scope.active and scope.mcp_owner is not None:
                            folded_name = name.casefold()
                            needs_alias = any(part in folded_name for part in scope.mcp_private_parts)
                            authorization = _McpTurn(scope, scope.mcp_owner, slot, path,
                                                     (file_info.st_dev, file_info.st_ino), native.run_id,
                                                     native.turn_id, needs_alias)
                            scope.mcp_turns[authorization] = None
            except _CAPTURE_ERRORS:
                _logger.warning("Evidattice could not authorize the pytest MCP turn.")
        yield opened, authorization


def bind_mcp_turn(path, *, authorization: _McpTurn | None, run_id: str | None = None,
                  turn_id: str | None = None) -> dict | None:
    """Witness a finalized turn from its original live pytest attempt, once."""
    token = capture_scope()
    if token is None or type(authorization) is not _McpTurn or authorization.owner is not token.scope:
        return None
    if ((run_id is not None and (type(run_id) is not str or run_id != authorization.run_id))
            or (turn_id is not None and (type(turn_id) is not str or turn_id != authorization.turn_id))):
        return None
    scope = token.scope
    with scope.mcp_lock:
        if not scope.active or scope.mcp_turns.get(authorization, False) is not None:
            return None
    alias = None
    try:
        path = Path(path)
        path = path.parent.resolve(strict=True) / path.name
        if path != authorization.path:
            return None
        before = path.stat(follow_symlinks=False)
        if (before.st_dev, before.st_ino) != authorization.file_id:
            return None
        source = snapshot_mcp_turn(path, slot=authorization.slot, run_id=authorization.run_id,
                                   turn_id=authorization.turn_id)
        after = path.stat(follow_symlinks=False)
        if not os.path.samestat(before, after):
            return None
        with scope.mcp_lock:
            if not scope.active or scope.mcp_turns.get(authorization, False) is not None:
                return None
            if authorization.needs_alias:
                alias = _link_mcp_alias(path, scope.mcp_private_parts)
                linked = snapshot_mcp_turn(alias, slot=authorization.slot, run_id=authorization.run_id,
                                           turn_id=authorization.turn_id)
                if (not os.path.samestat(before, alias.stat(follow_symlinks=False))
                        or linked != {**source, "path": alias.name}):
                    raise ValueError("MCP filename alias does not match the verified recording")
                source = linked
            owner = authorization.execution
            binding = _mcp_owner_binding_id(source, suite_run_id=owner.suite_run_id,
                                            logical_slot=owner.logical_slot, attempt_id=owner.attempt_id)
            scope.scenario._record_source_event(
                "pytest", "lifecycle", _MCP_TURN_BINDING, 1, "pytest", "declared", "test_reported",
                BehaviorObservation(binding), defer=False,
            )
            scope.mcp_turns[authorization] = source
            alias = None
    except (*_CAPTURE_ERRORS, TypeError):
        _logger.warning("Evidattice could not bind the pytest MCP turn.")
        return None
    finally:
        if alias is not None:
            try:
                alias.unlink(missing_ok=True)
            except OSError:
                _logger.warning("Evidattice could not remove an unused MCP recording alias.")
    return source.copy()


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


@contextmanager
def skip_condition(condition: str) -> Iterator[None]:
    """Attach a safe inventory label to a native skip raised inside this block."""
    condition = _skip_condition(condition)
    if condition is None:
        raise ValueError("pytest skip condition requires a safe label")
    try:
        yield
    except pytest.skip.Exception as error:
        previous = getattr(error, "_evidattice_skip_condition", condition)
        error._evidattice_skip_condition = condition if previous == condition else None
        raise


def _with_phase(phase: str) -> AbstractContextManager[None]:
    current = capture_scope()
    return bind_scope(_Token(current.scope, phase) if current is not None else None)


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("evidattice")
    group.addoption("--evidattice-recording", metavar="PATH", help="write one new behavior recording")
    group.addoption("--evidattice-inventory", metavar="PATH", help="read an independently supplied pytest inventory")
    group.addoption("--evidattice-build", metavar="ID", default="local", help="build ID for the behavior recording")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "evidattice(scenario=None, version='1', rename_from=None, params=None): approved behavior identity and aliases",
    )
    path = config.getoption("evidattice_recording")
    inventory_path = config.getoption("evidattice_inventory")
    if path is None:
        if inventory_path is not None:
            raise pytest.UsageError("An Evidattice inventory requires --evidattice-recording.")
        return
    path = Path(path).resolve()
    build = config.getoption("evidattice_build")
    dist = config.getoption("dist", default="no")
    distributed = bool(dist != "no" and (
        config.getoption("tx", default=()) or config.getoption("numprocesses", default=0)
    ))
    manifest = None
    worker = None
    if hasattr(config, "workerinput"):
        from ._pytest_distributed import worker_configuration

        worker = worker_configuration(config)
        if worker is None:
            return
        path = Path(worker["path"])
    elif inventory_path is not None:
        try:
            manifest = InventoryManifest(inventory_path, path, build_id=build, scheduler=dist if distributed else "serial")
        except (OSError, ValueError) as error:
            raise pytest.UsageError("Evidattice could not read the required inventory or reserve its outputs.") from error
    if distributed and worker is None:
        if manifest is None:
            raise pytest.UsageError("Distributed Evidattice recording requires --evidattice-inventory.")
        from ._pytest_distributed import DistributedCapture

        config.pluginmanager.register(DistributedCapture(config, path, manifest), "evidattice.pytest_scope.controller")
        return

    recorder = None
    if worker is None or worker["transport"]:
        try:
            recorder = BehaviorRecorder(path, build_id=build)
        except _CAPTURE_ERRORS as error:
            if manifest is None and worker is None:
                raise pytest.UsageError("Evidattice could not open the requested behavior recording.") from error
            _logger.warning("Evidattice could not open a recording source for this pytest process.")
    capture = _PytestCapture(config, path, recorder, manifest, worker)
    config.add_cleanup(capture.close)
    config.pluginmanager.register(capture, "evidattice.pytest_scope.capture")


class _PytestCapture:
    def __init__(self, config, path, recorder, manifest, worker):
        self._config = config
        self._path = path
        self._recorder = recorder
        self._retention = recorder._retention if recorder is not None else BehaviorRetention()
        self._manifest = manifest
        self._worker = worker
        self._suite_run_id = manifest.suite_run_id if manifest is not None else (worker or {}).get("suite_run_id")
        self._source = worker or {
            "worker": "controller", "generation": 1, "source_slot": "controller", "profile": "pytest",
        }
        inventory = manifest.inventory if manifest is not None else (worker or {}).get("inventory", {})
        self._side_slots = {}
        self._mcp_slots = {}
        for required in inventory.get("required", []):
            identity = (required["scenario"], required["version"], tuple(sorted(required["variant"].items())))
            keys = {(self._source["source_slot"] if source["slot"] == "attempt" else source["slot"], source["profile"])
                    for source in required["sources"]}
            self._side_slots[identity] = frozenset(keys - {(self._source["source_slot"], self._source["profile"])})
            if required.get("mcp_slots"):
                self._mcp_slots[identity] = frozenset(required["mcp_slots"])
        self._scopes: dict[_Lifetime, None] = {}
        self._closed = False
        self._item = None
        self._test_scope = None
        self._attempt = None
        self._attempts = []
        self._collection = []
        self._deselected = []
        self._slots = {}
        self._collection_status = "unknown"
        self._collection_failed = False
        self._start_written = False

    def _scope(self, identity, *, version="1", conditions) -> _Lifetime | None:
        if self._recorder is None:
            return None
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
        if scope is None:
            return
        with scope.mcp_lock:
            if not scope.active:
                return
            scope.active = False
            scope.mcp_private_parts = ()
        del self._scopes[scope]
        try:
            scope.manager.__exit__(None, None, None)
        except _CAPTURE_ERRORS:
            _logger.warning("Evidattice could not finish a pytest recording scope.")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            for scope in reversed(tuple(self._scopes)):
                self._finish(scope)
            if self._recorder is not None:
                self._recorder.close()
        except _CAPTURE_ERRORS:
            _logger.warning("Evidattice could not close the behavior recording.")

    def _safe(self, value, pattern):
        return (type(value) is str and len(value) <= 256 and pattern.fullmatch(value) is not None
                and not self._retention.is_private(value))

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
            self._retention.control(version, "scenario version", nonempty=True)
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
            if labels and self._retention.conditions(mapped) == mapped:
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

    def _collection_entry(self, item, slot):
        scenario, version, conditions, basis = self._identity(item)
        if basis == "local_identity":
            scenario = None
        if conditions.get("local_version"):
            version = None
        variant = conditions.get("parameters") if "local_parameter_key" not in conditions else None
        skip = any(item.iter_markers("skip"))
        for mark in item.iter_markers("skipif"):
            predicates = mark.args or (mark.kwargs.get("condition"),)
            if any(predicate is True for predicate in predicates):
                skip = True
            elif skip is False and any(type(predicate) is not bool for predicate in predicates):
                skip = None
        return {"slot": slot, "scenario": scenario, "version": version, "variant": variant, "skip": skip}

    def pytest_deselected(self, items):
        if self._manifest is not None or self._worker is not None:
            for item in items:
                self._deselected.append(self._collection_entry(item, f"deselected:{len(self._deselected) + 1}"))

    def pytest_collectreport(self, report):
        if report.failed:
            self._collection_failed = True

    def _write_start(self):
        self._manifest.write_start(
            collection=self._collection, deselected=self._deselected, expected_workers=[self._source],
            collection_status=self._collection_status,
        )
        self._start_written = True

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_finish(self, session):
        if self._manifest is None and self._worker is None:
            return
        self._collection_status = "failed" if self._collection_failed else "reconciled"
        for index, item in enumerate(session.items, start=1):
            slot = f"test:{index}"
            self._slots[item] = slot
            self._collection.append(self._collection_entry(item, slot))
        try:
            if self._worker is not None:
                from ._pytest_distributed import write_worker_collection

                if self._worker["transport"]:
                    write_worker_collection(self._worker, self._collection, self._deselected, self._collection_status)
            else:
                self._write_start()
        except _CAPTURE_ERRORS:
            _logger.warning("Evidattice could not write the pytest collection manifest.")

    def _new_attempt(self):
        self._end_attempt()
        identity, version, conditions, basis = self._identity(self._item)
        scope = self._scope(identity, version=version, conditions=conditions)
        self._test_scope = scope
        if scope is not None:
            scope.scenario._pytest_attempt = True
        self._attempt = {
            "id": uuid4().hex, "slot": self._slots.get(self._item), **self._source_fields(),
            "execution_id": None if scope is None else scope.scenario._execution_id,
            "reports": [], "state": "started",
        }
        _binding.set(None if scope is None else _Token(scope))
        if scope is not None:
            if (basis != "local_identity" and not conditions.get("local_version")
                    and "local_parameter_key" not in conditions):
                comparison = (identity, version, tuple(sorted(conditions["parameters"].items())))
                scope.source_slot = self._source["source_slot"]
                scope.side_slots = self._side_slots.get(comparison, frozenset())
                logical_slot = self._attempt["slot"]
                if comparison in self._mcp_slots and logical_slot is not None and self._suite_run_id is not None:
                    scope.mcp_slots = self._mcp_slots[comparison]
                    scope.mcp_directory = self._path.parent
                    scope.mcp_owner = _McpOwner(self._suite_run_id, logical_slot, self._attempt["id"])
                    scope.mcp_private_parts = _mcp_private_parts(self._item)
            self._native_event(scope.scenario, f"pytest.identity.{basis}")

    def _source_fields(self):
        return {key: self._source[key] for key in ("worker", "generation", "source_slot", "profile")}

    def _end_attempt(self):
        self._finish(self._test_scope)
        if self._attempt is not None:
            reports = self._attempt["reports"]
            outcomes = {report["outcome"] for report in reports}
            if "rerun" in outcomes:
                state = "rerun"
            elif _skipped_before_teardown(reports):
                state = "skipped"
            elif any(report["phase"] == "teardown" and report["outcome"] is not None for report in reports):
                state = "completed"
            else:
                state = "interrupted"
            self._attempt["state"] = state
            if self._manifest is not None or self._worker is not None:
                if self._test_scope is not None:
                    turns = [source for source in self._test_scope.mcp_turns.values() if source is not None]
                    self._test_scope.mcp_turns.clear()
                    if turns:
                        self._attempt["mcp_turns"] = turns
                self._attempts.append(self._attempt)
        self._attempt = None
        self._test_scope = None

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_protocol(self, item):
        binding = _binding.set(None)
        self._item = item
        try:
            return (yield)
        finally:
            try:
                self._end_attempt()
            finally:
                self._item = None
                _binding.reset(binding)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_setup(self):
        if self._item is not None:
            # The rerun plugin executes setup repeatedly inside one protocol call.
            self._new_attempt()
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
    def pytest_runtest_makereport(self, call):
        report = yield
        if self._attempt is not None and report.when in _PHASES and report.outcome in _OUTCOMES:
            report.evidattice_attempt = {
                "id": self._attempt["id"], "execution_id": self._attempt["execution_id"],
                "initial_outcome": report.outcome,
            }
            if report.skipped and not hasattr(report, "wasxfail") and call.excinfo is not None:
                error = call.excinfo.value
                if isinstance(error, pytest.skip.Exception):
                    condition = _skip_condition(getattr(error, "_evidattice_skip_condition", None))
                    if condition is not None:
                        report.evidattice_attempt["skip_condition"] = condition
            self._attempt["reports"].append({
                "phase": report.when, "initial_outcome": report.outcome, "outcome": None,
            })
            scenario = current_scenario()
            if scenario is not None:
                with _with_phase(report.when):
                    self._native_event(scenario, f"pytest.{report.when}.{report.outcome}")
        return report

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_logreport(self, report):
        attempt = getattr(report, "evidattice_attempt", None)
        if self._attempt is None or not attempt or attempt["id"] != self._attempt["id"]:
            return
        if report.outcome not in _REPORT_OUTCOMES:
            return
        for phase in self._attempt["reports"]:
            if phase["phase"] == report.when and phase["outcome"] is None:
                phase["outcome"] = report.outcome
                if phase["initial_outcome"] == report.outcome == "skipped" and (
                    condition := _skip_condition(attempt.get("skip_condition"))
                ) is not None:
                    phase["skip_condition"] = condition
                    if self._test_scope is not None:
                        with _with_phase(report.when):
                            self._native_event(self._test_scope.scenario, _skip_condition_kind(report.when, condition))
                if phase["initial_outcome"] != report.outcome and self._test_scope is not None:
                    with _with_phase(report.when):
                        self._native_event(self._test_scope.scenario, f"pytest.{report.when}.{report.outcome}")
                break

    def _stop_reason(self, session):
        if session.exitstatus == pytest.ExitCode.INTERRUPTED and not self._collection_failed:
            return "interrupt"
        if session.shouldfail and session.config.getoption("maxfail", default=0):
            return "maxfail"
        return None

    @pytest.hookimpl(wrapper=True, trylast=True)
    def pytest_sessionfinish(self, session):
        result = yield
        if self._manifest is None and self._worker is None:
            return result
        self.close()
        source = None
        if self._recorder is not None:
            try:
                source = snapshot_source(self._path, slot=self._source["source_slot"],
                                         profile=self._source["profile"], run_id=self._recorder._run_id)
            except _CAPTURE_ERRORS:
                _logger.warning("A pytest recording source could not be verified.")
        try:
            if self._worker is not None:
                self._config.workeroutput["evidattice_attempts"] = self._attempts
                if source is not None:
                    self._config.workeroutput["evidattice_scope"] = source
            else:
                if not self._start_written:
                    try:
                        self._write_start()
                    except _CAPTURE_ERRORS:
                        _logger.warning("The pytest start manifest remains unavailable.")
                self._manifest.write_final(
                    collection=self._collection, deselected=self._deselected,
                    workers=[{**self._source, "state": "finished", "exitstatus": int(session.exitstatus),
                              "collection_status": self._collection_status}],
                    attempts=self._attempts, sources=[] if source is None else [source],
                    session_exit=int(session.exitstatus), collection_status=self._collection_status,
                    attribution="verified", stop_reason=self._stop_reason(session),
                )
        except _CAPTURE_ERRORS:
            _logger.warning("Evidattice could not finalize the pytest evidence manifest.")
        return result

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
