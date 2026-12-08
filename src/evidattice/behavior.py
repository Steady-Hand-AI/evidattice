"""Record scoped application behavior into a portable SQLite file."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import stat
from threading import current_thread
import time
from types import TracebackType
from typing import Literal, get_args
from uuid import uuid4

from ._behavior_values import (
    CUTOFF_EVENT_KINDS,
    CutoffKind,
    DurationBound,
    DurationType,
    MeasurementStatus,
    MeasurementType,
    MeasurementValue,
    MetricScale,
    record_censored_duration,
    record_measurement,
)
from ._storage import connect, finalize_connection, insert_row, read_schema, verify_portable
from ._types import RecorderError, _JSONValue
from ._values import MISSING, canonical_bytes, json_text, validate_control

__all__ = ["BehaviorEvent", "BehaviorObject", "BehaviorRecorder"]

EventRelation = Literal["parent", "retry", "message", "causal"]
StatePhase = Literal["before", "after"]


@dataclass(frozen=True, slots=True)
class BehaviorEvent:
    """A recorded event scoped to one scenario execution."""

    event_id: str
    _run_id: str
    _execution_id: str


@dataclass(frozen=True, slots=True)
class BehaviorObject:
    """A typed object scoped to one recording run."""

    object_id: str
    _run_id: str

_SIDECARS = ("-wal", "-shm", "-journal")
_PROFILE_REQUIREMENTS = "Behavior recording requires SQLite 3.35 or later with JSON1, foreign keys and local WAL."


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _recording_file(path: str | os.PathLike[str]) -> Path:
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise ValueError("path must name a new local recording file")
    return Path(raw).absolute()


def _sidecars_exist(path: Path) -> bool:
    return any(os.path.lexists(str(path) + suffix) for suffix in _SIDECARS)


def _matches_reservation(path: Path, reserved: os.stat_result) -> bool:
    try:
        current = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(current.st_mode) and os.path.samestat(reserved, current)


def _discard_empty_reservation(path: Path, reserved: os.stat_result) -> None:
    try:
        current = path.lstat()
        if os.path.samestat(reserved, current) and not current.st_size and not _sidecars_exist(path):
            path.unlink()
    except OSError:
        pass


def _close_connection(connection: sqlite3.Connection) -> str | None:
    try:
        connection.close()
    except sqlite3.Error:
        return "storage_error"
    return None


class BehaviorRecorder:
    """Synchronously record behavior owned by one process and thread.

    Supply a new recording file path in an existing directory. Use
    :meth:`scenario` to scope operations and explicit measurements. A context
    manager closes the recording, or call :meth:`close` explicitly.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        project_id: str = "local",
        suite_id: str = "default",
        build_id: str = "local",
    ) -> None:
        for name, value in (("project_id", project_id), ("suite_id", suite_id), ("build_id", build_id)):
            validate_control(value, name, nonempty=True)
        if sqlite3.sqlite_version_info < (3, 35, 0):
            raise RecorderError(_PROFILE_REQUIREMENTS)

        self._path = _recording_file(path)
        self._run_id = uuid4().hex
        self._owner = (os.getpid(), current_thread())
        self._executions: set[str] = set()
        self._capture_failed = False
        self._close_error: str | None = None
        self._connection: sqlite3.Connection | None = self._initialize(project_id, suite_id, build_id)

    def _initialize(self, project_id: str, suite_id: str, build_id: str) -> sqlite3.Connection:
        # Keep SQLite's main and sidecar paths independent of a directory alias.
        storage_path = self._path.parent.resolve(strict=True) / self._path.name
        if _sidecars_exist(storage_path):
            raise FileExistsError("The behavior recording has a pre-existing SQLite sidecar.")
        fd = os.open(storage_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            reserved = os.fstat(fd)
        finally:
            os.close(fd)

        connection = None
        try:
            if (not _matches_reservation(storage_path, reserved)
                    or not _matches_reservation(self._path, reserved)
                    or _sidecars_exist(storage_path)):
                raise FileExistsError("The behavior recording reservation changed during initialization.")
            connection = connect(storage_path, timeout=1.0)
            if connection.execute("SELECT json_valid('{}')").fetchone() != (1,):
                raise RecorderError(_PROFILE_REQUIREMENTS)
            if connection.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                raise RecorderError(_PROFILE_REQUIREMENTS)
            connection.execute("PRAGMA synchronous=FULL")
            connection.executescript(read_schema("schema_behavior.sql"))
            if connection.execute("PRAGMA foreign_keys").fetchone() != (1,):
                raise RecorderError(_PROFILE_REQUIREMENTS)
            insert_row(connection, "runs", {
                "run_id": self._run_id, "project_id": project_id, "suite_id": suite_id,
                "build_id": build_id, "started_at": _now(),
            })
        except BaseException as error:
            if connection is None or _close_connection(connection) is None:
                _discard_empty_reservation(storage_path, reserved)
            if isinstance(error, sqlite3.OperationalError) and "no such function: json_valid" in str(error):
                raise RecorderError(_PROFILE_REQUIREMENTS) from error
            raise
        self._storage_path = storage_path
        self._reservation = reserved
        return connection

    def __enter__(self) -> "BehaviorRecorder":
        self._require_connection()
        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        try:
            self.close()
        except Exception:
            if exception is None:
                raise

    def _require_owner(self) -> None:
        if self._owner != (os.getpid(), current_thread()):
            raise RuntimeError("Use the behavior recorder from its creating process and thread.")

    def _require_connection(self) -> sqlite3.Connection:
        self._require_owner()
        if self._connection is None:
            raise RuntimeError("The behavior recorder is closed.")
        return self._connection

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        connection = self._require_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection
        except sqlite3.Error:
            self._capture_failed = True
            raise

    @contextmanager
    def scenario(
        self,
        id: str,
        *,
        version: str = "1",
        conditions: _JSONValue = None,
    ) -> Iterator["_Scenario"]:
        """Scope operations, measurements and explicit relationships to one execution."""
        validate_control(id, "scenario id", nonempty=True)
        validate_control(version, "scenario version", nonempty=True)
        encoded_conditions = canonical_bytes({} if conditions is None else conditions)
        if len(encoded_conditions) > 65_536:
            raise ValueError("scenario conditions exceed 65536 encoded bytes")
        execution_id = uuid4().hex
        with self._write() as connection:
            insert_row(connection, "scenario_executions", {
                "run_id": self._run_id, "execution_id": execution_id, "scenario_id": id,
                "scenario_version": version, "started_at": _now(),
                "conditions_json": encoded_conditions.decode("ascii"),
            })
        self._executions.add(execution_id)

        outcome = "returned"
        try:
            yield _Scenario(self, execution_id)
        except BaseException:
            outcome = "exception"
            raise
        finally:
            self._executions.remove(execution_id)
            try:
                with self._write() as connection:
                    connection.execute(
                        "UPDATE scenario_executions SET ended_at=?, native_outcome=? "
                        "WHERE run_id=? AND execution_id=?",
                        (_now(), outcome, self._run_id, execution_id),
                    )
            except Exception:
                self._capture_failed = True
                if outcome == "returned":
                    raise

    def _destination_error(self) -> str | None:
        paths = (self._path, self._storage_path)
        if not all(_matches_reservation(path, self._reservation) for path in paths):
            return "destination_changed"
        if any(_sidecars_exist(path) for path in paths):
            return "sidecars_remaining"
        return None

    def close(self) -> None:
        """Close and verify a single-file recording after all scopes have exited."""
        self._require_owner()
        if self._executions:
            raise RuntimeError("Exit all behavior scenarios before closing the recording.")
        if self._connection is not None:
            connection = self._connection
            try:
                if not _matches_reservation(self._storage_path, self._reservation):
                    self._close_error = "destination_changed"
                    raise RuntimeError("The behavior recording destination changed before close.")
                with self._write() as writer:
                    running = writer.execute(
                        "UPDATE operations SET status='incomplete' WHERE run_id=? AND status='running'",
                        (self._run_id,),
                    ).rowcount
                    unfinished = writer.execute(
                        "SELECT 1 FROM scenario_executions WHERE run_id=? AND ended_at IS NULL "
                        "UNION ALL SELECT 1 FROM operations "
                        "WHERE run_id=? AND status='timeout' AND native_outcome IS NULL LIMIT 1",
                        (self._run_id, self._run_id),
                    ).fetchone()
                    close_state = "incomplete" if self._capture_failed or running or unfinished else "clean"
                    writer.execute(
                        "UPDATE runs SET ended_at=?, close_state=? WHERE run_id=?",
                        (_now(), close_state, self._run_id),
                    )
                deadline = time.monotonic() + 5.0
                self._close_error = finalize_connection(connection, deadline=deadline, busy_timeout_ms=1000)
            except BaseException:
                if self._close_error is None:
                    self._close_error = "storage_error"
                raise
            finally:
                self._connection = None
                close_error = _close_connection(connection)
                if self._close_error is None:
                    self._close_error = close_error
            if self._close_error is None:
                self._close_error = (
                    self._destination_error()
                    or verify_portable(
                        self._storage_path, deadline=deadline,
                        expected_header=(0x46524248, 7), expected_run_id=self._run_id,
                    )
                    or self._destination_error()
                )
        if self._close_error is not None:
            raise RuntimeError(f"The behavior recording could not be closed portably ({self._close_error}).")


class _Scenario:
    """An active execution of a recorded scenario."""

    def __init__(self, recorder: BehaviorRecorder, execution_id: str) -> None:
        self._recorder = recorder
        self._execution_id = execution_id

    @property
    def execution_id(self) -> str:
        """The ID of this particular scenario execution."""
        return self._execution_id

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self._recorder._require_owner()
        if self._execution_id not in self._recorder._executions:
            raise RuntimeError("Record behavior inside its scenario context.")
        with self._recorder._write() as connection:
            yield connection

    def _scope(self) -> dict[str, str]:
        return {"run_id": self._recorder._run_id, "execution_id": self._execution_id}

    def _event_id(self, event: BehaviorEvent) -> str:
        if (type(event) is not BehaviorEvent or event._run_id != self._recorder._run_id
                or event._execution_id != self._execution_id):
            raise ValueError("an event handle must belong to this scenario execution")
        return event.event_id

    def _object_id(self, item: BehaviorObject) -> str:
        if type(item) is not BehaviorObject or item._run_id != self._recorder._run_id:
            raise ValueError("an object handle must belong to this recording run")
        return item.object_id

    def business_event(
        self, kind: str, *, source_id: str, source_event_id: str, component: str, version: int = 1,
    ) -> BehaviorEvent:
        """Record a business occurrence under the application's original source IDs.

        Repeating the same source occurrence in this execution returns its
        existing handle. Changing its kind, version or component raises ValueError.
        """
        validate_control(kind, "business event kind", nonempty=True)
        validate_control(source_id, "event source ID", nonempty=True)
        validate_control(source_event_id, "source occurrence ID", nonempty=True)
        validate_control(component, "event component", nonempty=True)
        if kind in CUTOFF_EVENT_KINDS.values():
            raise ValueError("timeout and deadline event kinds are reserved for witnessed wait cutoffs")
        if type(version) is not int or not 1 <= version < 2**63:
            raise ValueError("event version must be a positive signed 64-bit integer")

        with self._write() as connection:
            existing = connection.execute(
                "SELECT event_id, family, kind, event_version, component FROM events "
                "WHERE run_id=? AND execution_id=? AND source_id=? AND source_event_id=?",
                (self._recorder._run_id, self._execution_id, source_id, source_event_id),
            ).fetchone()
            if existing is not None:
                if existing[1:] != ("business", kind, version, component):
                    raise ValueError("the source occurrence is already recorded with different metadata")
                event_id = existing[0]
            else:
                event_id = uuid4().hex
                insert_row(connection, "events", {
                    **self._scope(), "event_id": event_id, "family": "business", "kind": kind,
                    "event_version": version, "source_id": source_id, "source_event_id": source_event_id,
                    "component": component, "provenance": "declared", "witness_class": "app_reported",
                    "observed_at": _now(), "timestamp_source": "system_utc", "monotonic_ns": time.monotonic_ns(),
                })
        return BehaviorEvent(event_id, self._recorder._run_id, self._execution_id)

    def record_object(self, object_type: str) -> BehaviorObject:
        """Create a run-local object of the given type and return its handle."""
        validate_control(object_type, "object type", nonempty=True)
        object_id = uuid4().hex
        with self._write() as connection:
            insert_row(connection, "objects", {
                "run_id": self._recorder._run_id, "object_id": object_id, "object_type": object_type,
            })
        return BehaviorObject(object_id, self._recorder._run_id)

    def link_event_object(self, event: BehaviorEvent, item: BehaviorObject, *, qualifier: str) -> None:
        """Attach a qualified object membership to an event in this scenario once."""
        validate_control(qualifier, "membership qualifier")
        event_id, object_id = self._event_id(event), self._object_id(item)
        with self._write() as connection:
            insert_row(connection, "event_objects", {
                **self._scope(), "event_id": event_id, "object_id": object_id, "qualifier": qualifier,
            }, conflict="run_id, execution_id, event_id, object_id, qualifier")

    def relate_objects(
        self, source: BehaviorObject, target: BehaviorObject, *, witness: BehaviorEvent,
        relation: str, qualifier: str,
    ) -> None:
        """Record a directed, qualified relation with an explicit witness event."""
        validate_control(relation, "object relation", nonempty=True)
        validate_control(qualifier, "object relation qualifier")
        source_id, target_id = self._object_id(source), self._object_id(target)
        witness_id = self._event_id(witness)
        with self._write() as connection:
            insert_row(connection, "object_relations", {
                **self._scope(), "relation_id": uuid4().hex, "source_object_id": source_id,
                "target_object_id": target_id, "witness_event_id": witness_id,
                "relation": relation, "qualifier": qualifier,
            })

    def link_events(
        self, source: BehaviorEvent, target: BehaviorEvent, *, witness: BehaviorEvent,
        relation: EventRelation, qualifier: str,
    ) -> None:
        """Record an explicit directed event edge and the event that witnesses it."""
        if type(relation) is not str or relation not in get_args(EventRelation):
            raise ValueError("an event relation must be parent, retry, message or causal")
        validate_control(qualifier, "event edge qualifier")
        source_id, target_id = self._event_id(source), self._event_id(target)
        if source_id == target_id:
            raise ValueError("an event edge requires distinct endpoints")
        witness_id = self._event_id(witness)
        with self._write() as connection:
            insert_row(connection, "event_edges", {
                **self._scope(), "edge_id": uuid4().hex, "source_event_id": source_id,
                "target_event_id": target_id, "witness_event_id": witness_id,
                "relation": relation, "qualifier": qualifier,
            })

    def state(self, item: BehaviorObject, event: BehaviorEvent, *, phase: StatePhase, projection: str) -> None:
        """Identify a named before or after projection for an object at an event."""
        if type(phase) is not str or phase not in get_args(StatePhase):
            raise ValueError("an object state phase must be before or after")
        validate_control(projection, "state projection", nonempty=True)
        object_id, event_id = self._object_id(item), self._event_id(event)
        with self._write() as connection:
            insert_row(connection, "object_states", {
                **self._scope(), "state_id": uuid4().hex, "object_id": object_id, "event_id": event_id,
                "phase": phase, "projection": projection,
            })

    def measure(
        self,
        key: str,
        value: MeasurementValue = MISSING,
        *,
        value_type: MeasurementType,
        status: MeasurementStatus = "present",
        reason: str | None = None,
        namespace: str = "app",
        version: int = 1,
        unit: str = "1",
        scale: MetricScale | None = None,
        duration: bool = False,
    ) -> None:
        """Record an application-reported value using its declared type.

        Pass None explicitly for a present null. For an unavailable value,
        omit the value and supply a reason. Invalid input raises ValueError.
        Use duration=True for exact or unavailable samples of a duration
        metric shared with measure_censored. Its default scale is ratio.
        """
        with self._write() as connection:
            record_measurement(
                connection, run_id=self._recorder._run_id, execution_id=self._execution_id,
                key=key, value=value, value_type=value_type, status=status, reason=reason,
                namespace=namespace, version=version, unit=unit, scale=scale, duration=duration,
            )

    def measure_censored(
        self,
        key: str,
        bound: DurationBound,
        *,
        value_type: DurationType,
        unit: str,
        inclusive: bool,
        reason: str,
        cutoff: _Wait | None = None,
        namespace: str = "app",
        version: int = 1,
        scale: MetricScale = "ratio",
    ) -> None:
        """Record a time-to-completion lower bound from this scenario's witnessed cutoff."""
        if type(cutoff) is not _Wait or cutoff._scenario is not self or cutoff._cutoff_event_id is None:
            raise ValueError("a censored duration requires a witnessed cutoff from this scenario")
        with self._write() as connection:
            record_censored_duration(
                connection, run_id=self._recorder._run_id, execution_id=self._execution_id,
                cutoff_event_id=cutoff._cutoff_event_id, key=key, bound=bound, value_type=value_type,
                unit=unit, inclusive=inclusive, reason=reason, namespace=namespace, version=version, scale=scale,
            )

    def _event(
        self, connection: sqlite3.Connection, kind: str, operation_id: str,
        name: str, observed_at: str, monotonic_ns: int, *, unfinished: bool = False,
    ) -> str:
        event_id = uuid4().hex
        details: dict[str, str | bool] = {"operation_id": operation_id, "name": name}
        if unfinished:
            details["unfinished"] = True
        insert_row(connection, "events", {
            "run_id": self._recorder._run_id, "execution_id": self._execution_id,
            "event_id": event_id, "family": "function", "kind": kind,
            "source_id": "application", "source_event_id": event_id, "component": "behavior",
            "provenance": "observed", "witness_class": "app_reported",
            "observed_at": observed_at, "timestamp_source": "system_utc", "monotonic_ns": monotonic_ns,
            "details_json": json_text(details),
        })
        return event_id

    @contextmanager
    def operation(self, name: str) -> Iterator[None]:
        """Record the start and native outcome of ordinary Python work."""
        with self._operation(name):
            yield

    def wait(self, name: str) -> AbstractContextManager[_Wait]:
        """Scope a local wait and allow the application to report an observed cutoff."""
        return self._operation(name)

    @contextmanager
    def _operation(self, name: str) -> Iterator[_Wait]:
        validate_control(name, "operation name", nonempty=True)
        operation_id = uuid4().hex
        started_at, started_ns = _now(), time.monotonic_ns()
        with self._write() as connection:
            start = self._event(connection, "function.start", operation_id, name, started_at, started_ns)
            insert_row(connection, "operations", {
                "run_id": self._recorder._run_id, "execution_id": self._execution_id,
                "operation_id": operation_id, "kind": "function", "start_event_id": start,
                "started_at": started_at,
            })

        wait = _Wait(self, operation_id, name, started_ns)
        native_error: BaseException | None = None
        try:
            yield wait
        except BaseException as error:
            native_error = error
            raise
        finally:
            wait._active = False
            try:
                self._finish_operation(operation_id, name, started_ns, native_error, wait._cutoff_event_id)
            except Exception:
                self._recorder._capture_failed = True
                if native_error is None:
                    raise

    def _finish_operation(
        self, operation_id: str, name: str, started_ns: int,
        native_error: BaseException | None, cutoff_event_id: str | None,
    ) -> None:
        outcome = "exception" if native_error is not None else "returned"
        exception_type = None
        if native_error is not None:
            name_of_type = type.__getattribute__(type(native_error), "__name__")
            try:
                exception_type = validate_control(name_of_type, "exception type", nonempty=True)
            except ValueError:
                pass
        ended_ns, ended_at = time.monotonic_ns(), _now()
        scope = (self._recorder._run_id, self._execution_id, operation_id)
        with self._write() as connection:
            if cutoff_event_id is None:
                terminal = self._event(connection, f"function.{outcome}", operation_id, name, ended_at, ended_ns)
                updated = connection.execute(
                    "UPDATE operations SET end_event_id=?, ended_at=?, elapsed_ns=?, status=?, "
                    "native_outcome=?, exception_type=? WHERE run_id=? AND execution_id=? AND operation_id=? "
                    "AND status='running'",
                    (terminal, ended_at, ended_ns - started_ns, outcome, outcome, exception_type, *scope),
                ).rowcount
            else:
                updated = connection.execute(
                    "UPDATE operations SET native_outcome=?, exception_type=? "
                    "WHERE run_id=? AND execution_id=? AND operation_id=? AND status='timeout' "
                    "AND end_event_id=? AND native_outcome IS NULL",
                    (outcome, exception_type, *scope, cutoff_event_id),
                ).rowcount
            if updated != 1:
                raise RuntimeError("The recorded operation no longer has a pending outcome.")


class _Wait:
    """One wait scope that can witness one cutoff while it is active."""

    def __init__(self, scenario: _Scenario, operation_id: str, name: str, started_ns: int) -> None:
        self._scenario = scenario
        self._operation_id = operation_id
        self._name = name
        self._started_ns = started_ns
        self._active = True
        self._cutoff_event_id: str | None = None

    def cutoff(self, kind: CutoffKind, *, unfinished: bool) -> None:
        """Report a timeout or deadline at which the application witnessed unfinished work."""
        if type(kind) is not str or kind not in CUTOFF_EVENT_KINDS or unfinished is not True:
            raise ValueError("a cutoff requires a timeout or deadline with witnessed unfinished work")
        if not self._active or self._cutoff_event_id is not None:
            raise ValueError("report a cutoff once, while this wait is active")
        observed_ns, observed_at = time.monotonic_ns(), _now()
        with self._scenario._write() as connection:
            event_id = self._scenario._event(
                connection, CUTOFF_EVENT_KINDS[kind], self._operation_id,
                self._name, observed_at, observed_ns, unfinished=True,
            )
            # Publish the observed wait endpoint before a measurement can reference it.
            updated = connection.execute(
                "UPDATE operations SET end_event_id=?, ended_at=?, elapsed_ns=?, status='timeout' "
                "WHERE run_id=? AND execution_id=? AND operation_id=? AND status='running' "
                "AND native_outcome IS NULL",
                (event_id, observed_at, observed_ns - self._started_ns, self._scenario._recorder._run_id,
                 self._scenario._execution_id, self._operation_id),
            ).rowcount
            if updated != 1:
                raise RuntimeError("The recorded wait is no longer running.")
        self._cutoff_event_id = event_id
