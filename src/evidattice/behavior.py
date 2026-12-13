"""Record scoped application behavior into a portable SQLite file."""
from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
import os
from pathlib import Path
import sqlite3
import stat
from threading import Lock
import time
from types import TracebackType
from typing import Literal, get_args, overload
from uuid import uuid4

from ._behavior_authority import (
    BehaviorObservation,
    BehaviorProducer,
    _PRODUCER_WITNESS,
    _producer_registry,
    _validate_event_kind,
)
from ._behavior_coverage import (
    BehaviorCoverage,
    _CoverageAttempt,
    _CoverageCapture,
    _CoverageCompletion,
    close_coverage,
    coverage_family,
    coverage_id,
    coverage_json,
    receipt_scope,
    record_arrival,
    record_capture_loss,
    utc_instant,
    validate_coverage_limits,
)
from ._behavior_retention import BehaviorRetention, BehaviorTier, FieldStatus
from ._behavior_values import (
    CUTOFF_EVENT_KINDS,
    CutoffKind,
    DurationBound,
    DurationType,
    MeasurementStatus,
    MeasurementType,
    MeasurementValue,
    MetricScale,
    record_adapter_counts,
    record_censored_duration,
    record_measurement,
)
from ._behavior_writer import BehaviorSubmission, _BehaviorWriter
from ._storage import connect, finalize_connection, immediate_transaction, insert_row, read_schema, verify_portable
from ._types import RecorderError, _JSONValue
from ._values import MISSING, _Missing, canonical_bytes, json_text, parse_original_arguments, validate_control

__all__ = [
    "BehaviorCoverage", "BehaviorEvent", "BehaviorObject", "BehaviorObservation", "BehaviorProducer",
    "BehaviorRecorder", "BehaviorSubmission",
]

EventRelation = Literal["parent", "retry", "message", "causal"]
StatePhase = Literal["before", "after"]
CheckOutcome = Literal["pass", "fail", "unknown", "not_applicable", "skip"]
CorrelationScope = Literal["execution", "suite_run"]
_MEASUREMENT_REASON_CODES = {
    status: f"{status}_measurement" for status in get_args(MeasurementStatus) if status != "present"
}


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
_EVENT_PHASE: ContextVar[tuple[_Scenario, str] | None] = ContextVar("behavior_event_phase", default=None)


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
    """Record behavior from scenarios in threads in the creating process.

    Supply a new recording file path in an existing directory. Use
    :meth:`scenario` to scope operations and explicit measurements. Configure
    producers at construction to authorize additional source occurrences.
    T0 is the structural default. T1 and T2 retain explicitly selected fields
    subject to their tier and the UTF-8 byte limit. Use allow_members to select
    JSON Pointer paths in a named state projection or payload, and allow_values
    to approve exact check labels or object correlation keys.
    A member grant supersedes a whole-field grant for that field. A pointer to
    a container selects its subtree, while a pointer to a leaf keeps the path
    needed to reach it.
    Source events share a bounded queue. Use defer=True to receive an admission
    receipt without waiting for SQLite. Limits include work through commit.
    A context manager closes the recording, or call :meth:`close` explicitly.
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        project_id: str = "local",
        suite_id: str = "default",
        build_id: str = "local",
        tier: BehaviorTier = "T0",
        allow_fields: Iterable[str] = (),
        max_field_bytes: int = 4096,
        deny_values: Iterable[str] = (),
        producers: Iterable[BehaviorProducer] = (),
        allow_members: Mapping[str, Iterable[str]] | None = None,
        allow_values: Mapping[str, Iterable[str]] | None = None,
        max_pending_items: int = 64,
        max_pending_bytes: int = 4 * 1024 * 1024,
    ) -> None:
        self._retention = BehaviorRetention(
            tier, allow_fields, max_field_bytes, deny_values=deny_values,
            allow_members=allow_members, allow_values=allow_values,
        )
        for name, value in (("project_id", project_id), ("suite_id", suite_id), ("build_id", build_id)):
            self._retention.control(value, name, nonempty=True)
        self._producers = _producer_registry(producers, self._retention)
        self._project_id, self._suite_id, self._build_id = project_id, suite_id, build_id
        if sqlite3.sqlite_version_info < (3, 35, 0):
            raise RecorderError(_PROFILE_REQUIREMENTS)

        self._path = _recording_file(path)
        self._run_id = uuid4().hex
        self._pid = os.getpid()
        self._state_lock = Lock()
        self._write_lock = Lock()
        self._close_lock = Lock()
        self._executions: set[str] = set()
        self._closing = False
        self._close_error: str | None = None
        self._writer = _BehaviorWriter[BehaviorEvent](max_pending_items, max_pending_bytes)
        connection = self._initialize(project_id, suite_id, build_id)
        self._connection: sqlite3.Connection | None = connection
        try:
            self._writer.start()
        except BaseException:
            _close_connection(connection)
            self._connection = None
            raise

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
            connection = connect(storage_path, timeout=1.0, check_same_thread=False)
            if connection.execute("SELECT json_valid('{}')").fetchone() != (1,):
                raise RecorderError(_PROFILE_REQUIREMENTS)
            # Entering WAL mode writes the database header. Check foreign keys
            # first so a rejected start can discard its empty reservation.
            connection.execute("PRAGMA foreign_keys=ON")
            if connection.execute("PRAGMA foreign_keys").fetchone() != (1,):
                raise RecorderError(_PROFILE_REQUIREMENTS)
            if connection.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                raise RecorderError(_PROFILE_REQUIREMENTS)
            connection.execute("PRAGMA synchronous=FULL")
            connection.executescript(read_schema("schema_behavior.sql"))
            policy = dict(self._retention.metadata)
            if self._producers:
                policy["producers"] = [
                    {
                        "producer_id": producer.producer_id, "source_id": producer.source_id,
                        "family": producer.family, "kind": producer.kind, "mode": producer.mode,
                        "version": producer.version, "component": producer.component,
                        "scenario_id": producer.scenario_id, "scenario_version": producer.scenario_version,
                    }
                    for producer in self._producers
                ]
            self._policy = policy
            insert_row(connection, "runs", {
                "run_id": self._run_id, "project_id": project_id, "suite_id": suite_id,
                "build_id": build_id, "started_at": _now(), "policy_json": json_text(policy),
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
        if self._pid != os.getpid():
            raise RuntimeError("Use the behavior recorder from its creating process.")

    def _require_connection(self) -> sqlite3.Connection:
        self._require_owner()
        if self._connection is None:
            raise RuntimeError("The behavior recorder is closed.")
        return self._connection

    @contextmanager
    def _write(self, *, report_storage_loss: bool = True) -> Iterator[sqlite3.Connection]:
        self._require_owner()
        with self._write_lock:
            try:
                with immediate_transaction(self._require_connection()) as connection:
                    yield connection
            except sqlite3.Error:
                if report_storage_loss:
                    self._writer.note_storage_failure()
                raise

    @property
    def loss_counts(self) -> dict[str, int]:
        """Return a snapshot of overload and writer failures in this run."""
        self._require_owner()
        return self._writer.loss_counts

    @contextmanager
    def scenario(
        self,
        id: str,
        *,
        version: str = "1",
        conditions: _JSONValue = None,
    ) -> Iterator["_Scenario"]:
        """Scope operations, measurements and explicit relationships to one execution."""
        self._require_owner()
        self._retention.control(id, "scenario id", nonempty=True)
        self._retention.control(version, "scenario version", nonempty=True)
        retained_conditions = self._retention.conditions({} if conditions is None else conditions)
        encoded_conditions = json_text(retained_conditions)
        if len(encoded_conditions.encode("utf-8")) > 65_536:
            raise ValueError("scenario conditions exceed 65536 encoded bytes")
        execution_id = uuid4().hex
        execution = _Scenario(self, execution_id, id, version)
        with self._state_lock:
            if self._closing:
                raise RuntimeError("The behavior recorder is closed.")
            self._executions.add(execution_id)
        try:
            try:
                with self._write() as connection:
                    insert_row(connection, "scenario_executions", {
                        "run_id": self._run_id, "execution_id": execution_id, "scenario_id": id,
                        "scenario_version": version, "started_at": _now(),
                        "conditions_json": encoded_conditions,
                    })
            except sqlite3.Error:
                execution._recording = False
            outcome = "returned"
            try:
                yield execution
            except BaseException:
                outcome = "exception"
                raise
            finally:
                with self._state_lock:
                    execution._accepting = False
                if execution._recording:
                    self._writer.wait_scope(execution_id)
                    try:
                        execution._finish(outcome)
                    except sqlite3.Error:
                        # The scenario row stays unfinished and the loss was counted.
                        pass
        finally:
            with self._state_lock:
                execution._coverage_captures.clear()
                self._executions.remove(execution_id)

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
        with self._close_lock:
            with self._state_lock:
                if self._executions:
                    raise RuntimeError("Exit all behavior scenarios before closing the recording.")
                self._closing = True
            if self._connection is not None:
                self._writer.stop()
                with self._write_lock:
                    self._finalize()
            if self._close_error is not None:
                raise RuntimeError(f"The behavior recording could not be closed portably ({self._close_error}).")

    def _verify_portable(self, deadline: float) -> str | None:
        return self._destination_error() or verify_portable(
            self._storage_path, deadline=deadline,
            expected_header=(0x46524248, 7), expected_run_id=self._run_id,
        ) or self._destination_error()

    def _finalize(self) -> None:
        connection = self._require_connection()
        deadline = time.monotonic() + 5.0
        try:
            if not all(_matches_reservation(path, self._reservation) for path in (self._path, self._storage_path)):
                self._close_error = "destination_changed"
                return
            ready = self._prepare_close(connection)
            self._close_error = finalize_connection(connection, deadline=deadline, busy_timeout_ms=1000)
            if self._close_error is None and ready:
                self._close_error = self._verify_portable(deadline)
                if self._close_error is None:
                    # Publish clean only after the WAL is gone and the main file can reopen alone.
                    with immediate_transaction(connection):
                        connection.execute("UPDATE runs SET close_state='clean' WHERE run_id=?", (self._run_id,))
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
            self._close_error = self._verify_portable(deadline)

    def _prepare_close(self, connection: sqlite3.Connection) -> bool:
        losses = self.loss_counts
        policy = {**self._policy, "capture_loss": losses}
        with immediate_transaction(connection):
            running = connection.execute(
                "UPDATE operations SET status='incomplete' WHERE run_id=? AND status='running'",
                (self._run_id,),
            ).rowcount
            unfinished = connection.execute(
                "SELECT 1 FROM scenario_executions WHERE run_id=? AND ended_at IS NULL "
                "UNION ALL SELECT 1 FROM operations "
                "WHERE run_id=? AND status='timeout' AND native_outcome IS NULL LIMIT 1",
                (self._run_id, self._run_id),
            ).fetchone()
            connection.execute(
                "UPDATE runs SET ended_at=?, close_state='incomplete', policy_json=? WHERE run_id=?",
                (_now(), json_text(policy), self._run_id),
            )
        return not (losses or running or unfinished)


class _Scenario:
    """An active execution of a recorded scenario."""

    def __init__(self, recorder: BehaviorRecorder, execution_id: str, scenario_id: str, scenario_version: str) -> None:
        self._recorder = recorder
        self._execution_id = execution_id
        self._scenario_id = scenario_id
        self._scenario_version = scenario_version
        self._accepting = True
        self._recording = True
        self._coverage_captures: dict[str, _CoverageCapture] = {}
        self._coverage_close_lock = Lock()
        self._adapter_sources: set[str] = set()
        self._pytest_attempt = False

    def _finish(self, outcome: str) -> None:
        with self._coverage_close_lock, self._recorder._write() as connection:
            for identifier, capture in self._coverage_captures.items():
                _, lost = self._recorder._writer.coverage_state(capture)
                if capture.needs_refresh:
                    self._refresh_coverage(connection, identifier, capture, pending=0, lost=lost)
                elif lost > capture.stored:
                    record_capture_loss(connection, self._scope(), identifier, lost - capture.stored)
            connection.execute(
                "UPDATE scenario_executions SET ended_at=?, native_outcome=? WHERE run_id=? AND execution_id=?",
                (_now(), outcome, self._recorder._run_id, self._execution_id),
            )

    @property
    def execution_id(self) -> str:
        """The ID of this particular scenario execution."""
        return self._execution_id

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self._require_recording()
        with self._recorder._write() as connection:
            self._require_active()
            yield connection

    def _require_active(self) -> None:
        self._recorder._require_owner()
        with self._recorder._state_lock:
            if not self._accepting:
                raise RuntimeError("Record behavior inside its scenario context.")

    def _require_recording(self) -> None:
        self._require_active()
        if not self._recording:
            raise RecorderError("The scenario could not be recorded.")

    def _scope(self) -> dict[str, str]:
        return {"run_id": self._recorder._run_id, "execution_id": self._execution_id}

    def _capture_phase(self) -> str | None:
        phase = _EVENT_PHASE.get()
        return phase[1] if phase is not None and phase[0] is self else None

    def _event_details(self, details: dict) -> str:
        phase = self._capture_phase()
        if phase is not None:
            details["phase"] = phase
        return json_text(details)

    def _event_id(self, event: BehaviorEvent) -> str:
        if (type(event) is not BehaviorEvent or event._run_id != self._recorder._run_id
                or event._execution_id != self._execution_id):
            raise ValueError("an event handle must belong to this scenario execution")
        return event.event_id

    def _object_id(self, item: BehaviorObject) -> str:
        if type(item) is not BehaviorObject or item._run_id != self._recorder._run_id:
            raise ValueError("an object handle must belong to this recording run")
        return item.object_id

    @overload
    def business_event(
        self, kind: str, *, source_id: str, source_event_id: str, component: str, version: int = 1,
        payload: _JSONValue | _Missing = MISSING, source_metadata: _JSONValue | _Missing = MISSING,
        defer: Literal[False] = False,
    ) -> BehaviorEvent: ...

    @overload
    def business_event(
        self, kind: str, *, source_id: str, source_event_id: str, component: str, version: int = 1,
        payload: _JSONValue | _Missing = MISSING, source_metadata: _JSONValue | _Missing = MISSING,
        defer: Literal[True],
    ) -> BehaviorSubmission[BehaviorEvent]: ...

    def business_event(
        self, kind: str, *, source_id: str, source_event_id: str, component: str, version: int = 1,
        payload: _JSONValue | _Missing = MISSING, source_metadata: _JSONValue | _Missing = MISSING,
        defer: bool = False,
    ) -> BehaviorEvent | BehaviorSubmission[BehaviorEvent]:
        """Record an application-reported occurrence when no producers are configured.

        Repeating the same source occurrence in this execution returns its
        existing handle when the retained fact is unchanged. With configured
        producers, use submit_event or observe_event with the authorized capability.
        Pass defer=True for a receipt that distinguishes admission from commit.
        """
        if self._recorder._producers:
            raise ValueError("this source requires its configured producer capability")
        policy = self._recorder._retention
        policy.control(kind, "business event kind", nonempty=True)
        policy.control(source_id, "event source ID", nonempty=True)
        policy.control(component, "event component", nonempty=True)
        _validate_event_kind(kind, version)
        return self._record_source_event(
            source_id, "business", kind, version, component, "declared", "app_reported",
            BehaviorObservation(source_event_id, payload=payload, source_metadata=source_metadata),
            defer=defer,
        )

    def _require_producer(self, producer: BehaviorProducer) -> None:
        self._require_recording()
        if not any(candidate is producer for candidate in self._recorder._producers):
            raise ValueError("the producer capability is not registered for this recording")
        if producer.scenario_id != self._scenario_id or producer.scenario_version not in (None, self._scenario_version):
            raise ValueError("the producer capability is not authorized for this scenario")

    @overload
    def submit_event(
        self, producer: BehaviorProducer, *, source_event_id: str,
        payload: _JSONValue | _Missing = MISSING, source_metadata: _JSONValue | _Missing = MISSING,
        defer: Literal[False] = False,
    ) -> BehaviorEvent: ...

    @overload
    def submit_event(
        self, producer: BehaviorProducer, *, source_event_id: str,
        payload: _JSONValue | _Missing = MISSING, source_metadata: _JSONValue | _Missing = MISSING,
        defer: Literal[True],
    ) -> BehaviorSubmission[BehaviorEvent]: ...

    def submit_event(
        self, producer: BehaviorProducer, *, source_event_id: str,
        payload: _JSONValue | _Missing = MISSING, source_metadata: _JSONValue | _Missing = MISSING,
        defer: bool = False,
    ) -> BehaviorEvent | BehaviorSubmission[BehaviorEvent]:
        """Record a configured report, declaration or import with its source occurrence."""
        self._require_producer(producer)
        if producer.mode == "observe":
            raise ValueError("observed occurrences must come from the configured observer")
        return self._record_producer_event(
            producer, BehaviorObservation(source_event_id, payload=payload, source_metadata=source_metadata),
            defer=defer,
        )

    @overload
    def observe_event(self, producer: BehaviorProducer, *, defer: Literal[False] = False) -> BehaviorEvent: ...

    @overload
    def observe_event(self, producer: BehaviorProducer, *, defer: Literal[True]) -> BehaviorSubmission[BehaviorEvent]: ...

    def observe_event(
        self, producer: BehaviorProducer, *, defer: bool = False,
    ) -> BehaviorEvent | BehaviorSubmission[BehaviorEvent]:
        """Record the occurrence returned by the setup-owned source observer."""
        self._require_producer(producer)
        if producer.mode != "observe" or producer.observer is None:
            raise ValueError("this producer does not authorize an independent observation")
        try:
            observation = producer.observer()
        except Exception:
            observation = None
        if type(observation) is not BehaviorObservation:
            raise RecorderError("The configured observer did not return a valid source observation.")
        return self._record_producer_event(producer, observation, defer=defer)

    def _record_producer_event(
        self, producer: BehaviorProducer, observation: BehaviorObservation, *, defer: bool,
    ) -> BehaviorEvent | BehaviorSubmission[BehaviorEvent]:
        provenance, witness_class = _PRODUCER_WITNESS[producer.mode]
        return self._record_source_event(
            producer.source_id, producer.family, producer.kind, producer.version, producer.component,
            provenance, witness_class, observation, producer_id=producer.producer_id, defer=defer,
        )

    def _record_source_event(
        self, source_id: str, family: str, kind: str, version: int, component: str,
        provenance: str, witness_class: str, observation: BehaviorObservation, *, defer: bool,
        producer_id: str | None = None, adapter: dict | None = None,
    ) -> BehaviorEvent | BehaviorSubmission[BehaviorEvent]:
        self._require_recording()
        if type(defer) is not bool:
            raise ValueError("defer must be a boolean")
        observed_at, observed_ns = _now(), time.monotonic_ns()
        policy = self._recorder._retention
        policy.control(observation.source_event_id, "source occurrence ID", nonempty=True)
        details = {}
        if producer_id is not None:
            details["producer_id"] = producer_id
        if adapter is not None:
            details["adapter"] = policy.scope_value(adapter)
        if observation.source_metadata is not MISSING:
            metadata, dispositions = policy.mapping("source_metadata", observation.source_metadata)
            details.update(metadata=metadata, retention=dispositions)
        scope = self._scope()
        receipt = None
        if observation.coverage is not None:
            receipt = details["coverage"] = self._prepare_coverage_receipt(scope, observation)
        elif (observation.input_id is not None or observation.sampled is not False
              or type(observation.loss_count) is not int or observation.loss_count != 0):
            raise ValueError("a coverage receipt requires a coverage handle")
        artifact = None
        if observation.payload is not MISSING:
            payload_fields = {}
            artifact = policy.prepare_artifact(scope, "payload", observation.payload, dispositions=payload_fields)
            if payload_fields:
                details["payload_retention"] = payload_fields
        row = {
            **scope, "event_id": uuid4().hex, "family": family, "kind": kind,
            "event_version": version, "source_id": source_id, "source_event_id": observation.source_event_id,
            "component": component, "provenance": provenance, "witness_class": witness_class,
            "observed_at": observed_at, "timestamp_source": "system_utc", "monotonic_ns": observed_ns,
            "payload_ref": None if artifact is None else artifact["artifact_id"],
            "details_json": self._event_details(details),
        }
        size = len(json_text((row, artifact)).encode("utf-8"))
        recorder = self._recorder
        persist_source = self._persist_source_event

        def persist(admitted_before_completion: bool) -> BehaviorEvent:
            return persist_source(row, artifact, admitted_before_completion=admitted_before_completion)

        with recorder._state_lock:
            if not self._accepting:
                raise RuntimeError("Record behavior inside its scenario context.")
            capture = None
            settle = None
            if receipt is not None:
                identifier = receipt["coverage_id"]
                declared = self._coverage_captures.get(identifier)
                if (declared is not None and declared.accepting
                        and (declared.source_id, declared.family) == (source_id, family)):
                    capture = declared
                    settle = partial(self._settle_coverage, identifier, capture)
            submission = recorder._writer.admit(
                self._execution_id, size, persist, coverage=capture, settle_coverage=settle,
            )
        return submission if defer else submission.result()

    def _persist_source_event(
        self, row: dict, artifact: dict | None, *, admitted_before_completion: bool,
    ) -> BehaviorEvent:
        scope_key = (row["run_id"], row["execution_id"])
        details = parse_original_arguments(row["details_json"])
        # Phase describes the original capture, independent of repeated submissions.
        details.pop("phase", None)
        coverage_receipt = details.get("coverage")
        identity = tuple(row[name] for name in ("family", "kind", "event_version", "component", "provenance", "witness_class"))
        event_id, payload_ref = row["event_id"], row["payload_ref"]
        with self._recorder._write(report_storage_loss=False) as connection:
            if coverage_receipt is not None:
                coverage = BehaviorCoverage(coverage_receipt["coverage_id"], *scope_key)
                receipt_scope(connection, self._scope(), coverage, row["source_id"], row["family"])
            if artifact is not None:
                insert_row(connection, "artifacts", artifact)
            existing = connection.execute(
                "SELECT event_id, payload_ref, family, kind, event_version, component, provenance, witness_class, "
                "details_json FROM events "
                "WHERE run_id=? AND execution_id=? AND source_id=? AND source_event_id=?",
                (*scope_key, row["source_id"], row["source_event_id"]),
            ).fetchone()
            if existing is not None:
                stored = parse_original_arguments(existing[-1])
                source_fields = ("producer_id", "metadata", "retention", "coverage", "payload_retention", "adapter")
                source_details = {field: stored[field] for field in source_fields if field in stored}
                if existing[2:-1] != identity or canonical_bytes(source_details) != canonical_bytes(details):
                    raise ValueError("the source occurrence is already recorded with different metadata")
                event_id, previous_payload = existing[:2]
                if (payload_ref is None) != (previous_payload is None):
                    raise ValueError("the source occurrence is already recorded with a different payload")
                if payload_ref is not None:
                    artifacts = connection.execute(
                        "SELECT media_type, representation, policy_id, body_text, stored_sha256, stored_bytes, "
                        "observed_bytes, redacted, truncated, omitted_reason FROM artifacts "
                        "WHERE run_id=? AND execution_id=? AND artifact_id IN (?,?)",
                        (*scope_key, payload_ref, previous_payload),
                    ).fetchall()
                    if len(artifacts) != 2 or artifacts[0] != artifacts[1]:
                        raise ValueError("the source occurrence is already recorded with a different payload")
                    connection.execute(
                        "DELETE FROM artifacts WHERE run_id=? AND execution_id=? AND artifact_id=?",
                        (*scope_key, payload_ref),
                    )
            else:
                insert_row(connection, "events", row)
                if coverage_receipt is not None:
                    record_arrival(connection, self._scope(), coverage_receipt, row["observed_at"],
                                   admitted_before_completion=admitted_before_completion)
        return BehaviorEvent(event_id, *scope_key)

    def record_object(self, object_type: str) -> BehaviorObject:
        """Create a run-local object of the given type and return its handle."""
        self._recorder._retention.control(object_type, "object type", nonempty=True)
        object_id = uuid4().hex
        with self._write() as connection:
            insert_row(connection, "objects", {
                "run_id": self._recorder._run_id, "object_id": object_id, "object_type": object_type,
            })
        return BehaviorObject(object_id, self._recorder._run_id)

    def link_event_object(self, event: BehaviorEvent, item: BehaviorObject, *, qualifier: str) -> None:
        """Attach a qualified object membership to an event in this scenario once."""
        self._recorder._retention.control(qualifier, "membership qualifier")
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
        self._recorder._retention.control(relation, "object relation", nonempty=True)
        self._recorder._retention.control(qualifier, "object relation qualifier")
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
        self._recorder._retention.control(qualifier, "event edge qualifier")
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

    def state(
        self, item: BehaviorObject, event: BehaviorEvent, *, phase: StatePhase, projection: str,
        value: _JSONValue | _Missing = MISSING, status: FieldStatus = "present",
    ) -> None:
        """Identify a projection, optionally submitting its value for tiered retention."""
        if type(phase) is not str or phase not in get_args(StatePhase):
            raise ValueError("an object state phase must be before or after")
        policy = self._recorder._retention
        policy.control(projection, "state projection", nonempty=True)
        object_id, event_id = self._object_id(item), self._event_id(event)
        scope = self._scope()
        state_id = uuid4().hex
        with self._write() as connection:
            state_ref = None
            if value is not MISSING or status != "present":
                dispositions: dict = {}
                state_ref = policy.artifact(connection, scope, "state", value, status=status,
                                            selector=f"state.{projection}", dispositions=dispositions)
                if dispositions:
                    self._append_retention_detail(connection, event_id, "state_retention", {
                        "state_id": state_id, "fields": dispositions,
                    })
            insert_row(connection, "object_states", {
                **scope, "state_id": state_id, "object_id": object_id, "event_id": event_id,
                "phase": phase, "projection": projection, "state_ref": state_ref,
            })

    def _append_retention_detail(
        self, connection: sqlite3.Connection, event_id: str, field: str, entry: dict,
    ) -> None:
        scope = (self._recorder._run_id, self._execution_id, event_id)
        row = connection.execute(
            "SELECT details_json FROM events WHERE (run_id, execution_id, event_id) = (?, ?, ?)", scope,
        ).fetchone()
        if row is None:
            raise ValueError("a recorded witness event is required")
        details = parse_original_arguments(row[0])
        details.setdefault(field, []).append(entry)
        encoded = json_text(details)
        if len(encoded.encode("utf-8")) > 65_536:
            raise ValueError("behavior witness details exceed the encoded appending limit")
        connection.execute(
            "UPDATE events SET details_json = ? WHERE (run_id, execution_id, event_id) = (?, ?, ?)",
            (encoded, *scope),
        )

    def check(
        self, assertion_id: str, *, outcome: CheckOutcome, actual: _JSONValue | _Missing = MISSING,
        expected: _JSONValue | _Missing = MISSING, label: str | _Missing = MISSING, reason: str | None = None,
        actual_status: FieldStatus = "present", expected_status: FieldStatus = "present",
    ) -> BehaviorEvent:
        """Record an application-reported check, omitting optional reason text."""
        if type(outcome) is not str or outcome not in get_args(CheckOutcome):
            raise ValueError("unsupported behavior check outcome")
        if label is not MISSING and type(label) is not str:
            raise ValueError("a check label must be text")
        policy = self._recorder._retention
        policy.control(assertion_id, "assertion ID", nonempty=True)
        safe_reason = policy.reason(reason, "check reason", nullable=True)
        scope = self._scope()
        event_id = uuid4().hex
        fields: dict = {"actual": {}, "expected": {}, "label": {}}
        with self._write() as connection:
            actual_ref = policy.artifact(connection, scope, "check.actual", actual, status=actual_status,
                                         dispositions=fields["actual"])
            expected_ref = policy.artifact(connection, scope, "check.expected", expected, status=expected_status,
                                           dispositions=fields["expected"])
            label_ref = policy.artifact(connection, scope, "check.label", label, dispositions=fields["label"])
            insert_row(connection, "events", {
                **scope, "event_id": event_id, "family": "check", "kind": "check.recorded",
                "source_id": "application", "source_event_id": event_id, "component": "behavior",
                "provenance": "declared", "witness_class": "app_reported", "observed_at": _now(),
                "timestamp_source": "system_utc", "monotonic_ns": time.monotonic_ns(),
                "details_json": self._event_details({"label_ref": label_ref, "fields": fields}),
            })
            insert_row(connection, "checks", {
                **scope, "check_id": uuid4().hex, "event_id": event_id, "assertion_id": assertion_id,
                "outcome": outcome, "actual_ref": actual_ref, "expected_ref": expected_ref, "reason": safe_reason,
            })
        return BehaviorEvent(event_id, scope["run_id"], scope["execution_id"])

    def correlate(
        self, item: BehaviorObject, event: BehaviorEvent, *, namespace: str, key: str,
        mapping_version: int = 1, scope: CorrelationScope = "execution",
    ) -> str | None:
        """Submit a retained object correlation assertion in this execution or run.

        A field denied by retention has no correlation ID or persisted key.
        """
        if type(scope) is not str or scope not in get_args(CorrelationScope):
            raise ValueError("unsupported behavior correlation scope")
        if type(mapping_version) is not int or not 1 <= mapping_version < 2**63:
            raise ValueError("mapping version must be a positive signed 64-bit integer")
        validate_control(key, "object correlation key", nonempty=True)
        recorder = self._recorder
        policy = recorder._retention
        policy.control(namespace, "correlation namespace", nonempty=True)
        safe_key, dispositions = policy.mapping("object.key", key)
        object_id, event_id = self._object_id(item), self._event_id(event)
        scope_id = self._execution_id if scope == "execution" else recorder._run_id
        with self._write() as connection:
            if dispositions:
                self._append_retention_detail(connection, event_id, "object_key_retention", {
                    "namespace": namespace, "object_id": object_id, "scope_kind": scope, "scope_id": scope_id,
                    "mapping_version": mapping_version, **dispositions[""],
                })
                return None
            row = connection.execute(
                "SELECT object_type FROM objects WHERE run_id=? AND object_id=?", (recorder._run_id, object_id),
            ).fetchone()
            if row is None:
                raise ValueError("a recorded object is required")
            object_type = row[0]
            matching = connection.execute(
                "SELECT object_id FROM correlation_keys WHERE run_id=? AND scope_kind=? AND scope_id=? "
                "AND object_type=? AND namespace=? AND correlation_key=? AND mapping_version=?",
                (recorder._run_id, scope, scope_id, object_type, namespace, safe_key, mapping_version),
            ).fetchall()
            if any((object_id,) != match for match in matching):
                raise ValueError("the correlation key conflicts inside the declared scope")
            correlation_id = uuid4().hex
            insert_row(connection, "correlation_keys", {
                **self._scope(), "correlation_id": correlation_id, "project_id": recorder._project_id,
                "suite_id": recorder._suite_id, "build_id": recorder._build_id, "scope_kind": scope,
                "scope_id": scope_id, "object_type": object_type, "namespace": namespace,
                "correlation_key": safe_key, "mapping_version": mapping_version, "object_id": object_id,
                "witness_event_id": event_id, "mapping_json": json_text({"policy_id": policy.policy_id}),
            })
        return correlation_id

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
        Unavailable measurements retain a status-based reason code at every tier.
        Use duration=True for exact or unavailable samples of a duration
        metric shared with measure_censored. Its default scale is ratio.
        """
        policy = self._recorder._retention
        policy.control(key, "metric key", nonempty=True)
        policy.control(namespace, "metric namespace", nonempty=True)
        policy.control(unit, "metric unit", nonempty=True)
        reason = policy.reason(
            reason, "measurement reason", nullable=True,
            code=_MEASUREMENT_REASON_CODES.get(status) if type(status) is str else None,
        )
        if value_type == "text" and status == "present" and type(value) is str and policy.is_private(value):
            value, status, reason = MISSING, "redacted", "private_field"
        with self._write() as connection:
            record_measurement(
                connection, run_id=self._recorder._run_id, execution_id=self._execution_id,
                key=key, value=value, value_type=value_type, status=status, reason=reason,
                namespace=namespace, version=version, unit=unit, scale=scale, duration=duration,
                phase=self._capture_phase(),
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
        """Record a time-to-completion lower bound and a witnessed cutoff reason."""
        if type(cutoff) is not _Wait or cutoff._scenario is not self or cutoff._cutoff_event_id is None:
            raise ValueError("a censored duration requires a witnessed cutoff from this scenario")
        policy = self._recorder._retention
        policy.control(key, "metric key", nonempty=True)
        policy.control(namespace, "metric namespace", nonempty=True)
        policy.control(unit, "metric unit", nonempty=True)
        reason = policy.reason(reason, "measurement reason", code="cutoff_observed")
        with self._write() as connection:
            record_censored_duration(
                connection, run_id=self._recorder._run_id, execution_id=self._execution_id,
                cutoff_event_id=cutoff._cutoff_event_id, key=key, bound=bound, value_type=value_type,
                unit=unit, inclusive=inclusive, reason=reason, namespace=namespace, version=version, scale=scale,
            )

    def declare_coverage(
        self,
        *,
        source_id: str,
        family: str,
        population: _JSONValue,
        predicate: _JSONValue,
        window_start: datetime | str,
        window_end: datetime | str,
        terminal_barrier: str,
        expected_inputs: tuple[str, ...] | list[str],
    ) -> BehaviorCoverage:
        """Declare expected inputs for a scoped population before observing arrivals.

        The window includes its start and excludes its end. Even an empty
        inventory needs a terminal observer receipt to establish completion.
        """
        retention = self._recorder._retention
        source_id = retention.control(source_id, "coverage source ID", nonempty=True)
        family = coverage_family(retention.control(family, "coverage family", nonempty=True))
        terminal_barrier = retention.control(terminal_barrier, "terminal barrier", nonempty=True)
        if type(expected_inputs) not in (tuple, list):
            raise ValueError("expected coverage inputs must be a list or tuple of slot IDs")
        slots = [retention.control(slot, "coverage input ID", nonempty=True) for slot in expected_inputs]
        if len(slots) != len(set(slots)):
            raise ValueError("expected coverage input IDs must be distinct")
        start, end = utc_instant(window_start), utc_instant(window_end)
        if start >= end:
            raise ValueError("coverage window end must follow its start")
        population = retention.scope_value(population)
        predicate = retention.scope_value(predicate)
        scope = self._scope()
        coverage = BehaviorCoverage(uuid4().hex, scope["run_id"], scope["execution_id"])
        with self._write() as connection:
            insert_row(connection, "coverage", {
                **scope, "coverage_id": coverage.coverage_id, "family": family, "source_id": source_id,
                "population_json": coverage_json(population), "predicate_json": coverage_json(predicate),
                "window_start": start.isoformat(), "window_end": end.isoformat(), "terminal_barrier": terminal_barrier,
                "expected_inputs_json": coverage_json(slots), "retention_json": coverage_json(retention.metadata),
                "reason": "completion_not_observed",
            })
        with self._recorder._state_lock:
            if self._accepting:
                self._coverage_captures[coverage.coverage_id] = _CoverageCapture(source_id, family)
        return coverage

    def complete_coverage(
        self,
        coverage: BehaviorCoverage,
        *,
        witness: BehaviorEvent,
        loss_count: int = 0,
        sampled: bool = False,
        reason: str | None = None,
    ) -> None:
        """Reconcile trusted receipts and keep a provided incomplete reason categorical."""
        validate_coverage_limits(loss_count, sampled)
        reason = self._recorder._retention.reason(
            reason, "coverage reason", nullable=True, code="completion_reported_incomplete",
        )
        self._complete_coverage(coverage, witness, loss_count, sampled, reason)

    def _complete_coverage(self, coverage, witness, loss_count, sampled, reason, *, counts=None):
        completion = _CoverageCompletion(self._event_id(witness), loss_count, sampled, reason, counts is not None)
        scope = self._scope()
        identifier = coverage_id(coverage, scope)
        recorder = self._recorder
        with self._coverage_close_lock:
            capture = None
            try:
                with self._write() as connection:
                    with recorder._state_lock:
                        declared = self._coverage_captures.get(identifier)
                        if declared is not None and declared.accepting:
                            capture = declared
                            capture.attempt = _CoverageAttempt()
                    pending, lost = recorder._writer.coverage_state(capture) if capture is not None else (0, 0)
                    resolved = close_coverage(connection, scope, coverage, completion, capture_loss=lost, pending=pending)
                    if counts and capture is not None:
                        record_adapter_counts(connection, scope, capture.source_id, completion.witness_id, counts, resolved)
            except BaseException:
                if capture is not None:
                    self._resolve_coverage_attempt(capture, rolled_back=True)
                raise
            if capture is not None:
                capture.completion = completion
                capture.stored = lost
                capture.needs_refresh = pending > 0
                self._resolve_coverage_attempt(capture, rolled_back=False)
            return resolved

    def _resolve_coverage_attempt(self, capture: _CoverageCapture, *, rolled_back: bool) -> None:
        recorder = self._recorder
        with recorder._state_lock:
            attempt = capture.attempt
            assert attempt is not None
            capture.attempt = None
            capture.accepting = rolled_back
            recorder._writer.resolve_coverage_attempt(capture, attempt, rolled_back=rolled_back)

    def _settle_coverage(self, identifier: str, capture: _CoverageCapture) -> None:
        # Update the population before the writer releases this receipt. Never hold
        # the writer's admission condition while acquiring the SQLite write lock.
        with self._coverage_close_lock:
            if not capture.needs_refresh:
                return
            pending, lost = self._recorder._writer.coverage_state(capture)
            if pending and lost == capture.stored:
                return
            try:
                with self._recorder._write(report_storage_loss=False) as connection:
                    self._refresh_coverage(connection, identifier, capture, pending=pending, lost=lost)
            except sqlite3.Error:
                # Keep the conservative verdict and retry with the scenario's closing transaction.
                return
            capture.stored = lost
            capture.needs_refresh = pending > 0

    def _refresh_coverage(
        self, connection: sqlite3.Connection, identifier: str, capture: _CoverageCapture, *, pending: int, lost: int,
    ) -> None:
        scope = self._scope()
        coverage = BehaviorCoverage(identifier, scope["run_id"], scope["execution_id"])
        assert capture.completion is not None
        close_coverage(connection, scope, coverage, capture.completion, capture_loss=lost, pending=pending, refresh=True)

    def _prepare_coverage_receipt(
        self,
        scope: dict[str, str],
        observation: BehaviorObservation,
    ) -> dict[str, str | int | bool | None]:
        coverage = observation.coverage
        if coverage is None:
            raise ValueError("a coverage receipt requires a coverage handle")
        identifier = validate_control(coverage_id(coverage, scope), "coverage ID", nonempty=True)
        input_id = self._recorder._retention.control(
            observation.input_id, "coverage input ID", nullable=True, nonempty=True,
        )
        loss_count, sampled = observation.loss_count, observation.sampled
        validate_coverage_limits(loss_count, sampled)
        if input_id is None:
            return {"coverage_id": identifier, "input_id": None, "loss_count": loss_count, "sampled": sampled}
        if loss_count or sampled:
            raise ValueError("coverage loss and sampling require a terminal receipt")
        return {"coverage_id": identifier, "input_id": input_id}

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
            "details_json": self._event_details(details),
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
        self._require_active()
        self._recorder._retention.control(name, "operation name", nonempty=True)
        operation_id = None
        started_at, started_ns = _now(), time.monotonic_ns()
        if self._recording:
            operation_id = uuid4().hex
            try:
                with self._write() as connection:
                    start = self._event(connection, "function.start", operation_id, name, started_at, started_ns)
                    insert_row(connection, "operations", {
                        "run_id": self._recorder._run_id, "execution_id": self._execution_id,
                        "operation_id": operation_id, "kind": "function", "start_event_id": start,
                        "started_at": started_at,
                    })
            except sqlite3.Error:
                operation_id = None

        wait = _Wait(self, operation_id, name, started_ns)
        native_error: BaseException | None = None
        try:
            yield wait
        except BaseException as error:
            native_error = error
            raise
        finally:
            wait._active = False
            if operation_id is not None:
                try:
                    self._finish_operation(operation_id, name, started_ns, native_error, wait._cutoff_event_id)
                except sqlite3.Error:
                    pass
                except Exception:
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
                exception_type = self._recorder._retention.control(name_of_type, "exception type", nonempty=True)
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

    def __init__(self, scenario: _Scenario, operation_id: str | None, name: str, started_ns: int) -> None:
        self._scenario = scenario
        self._operation_id = operation_id
        self._name = name
        self._started_ns = started_ns
        self._active = True
        self._cutoff_reported = False
        self._cutoff_event_id: str | None = None

    def cutoff(self, kind: CutoffKind, *, unfinished: bool) -> None:
        """Report a timeout or deadline at which the application witnessed unfinished work."""
        if type(kind) is not str or kind not in CUTOFF_EVENT_KINDS or unfinished is not True:
            raise ValueError("a cutoff requires a timeout or deadline with witnessed unfinished work")
        if not self._active or self._cutoff_reported:
            raise ValueError("report a cutoff once, while this wait is active")
        self._cutoff_reported = True
        if self._operation_id is None:
            return
        observed_ns, observed_at = time.monotonic_ns(), _now()
        try:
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
        except sqlite3.Error:
            return
        self._cutoff_event_id = event_id
