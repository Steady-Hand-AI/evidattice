"""Local fixture wiring for one authorized behavior execution."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import sqlite3
from threading import RLock
from uuid import uuid4

from ._behavior_authority import BehaviorObservation
from ._behavior_operations import HTTPClient, SQLiteConnection, WorkerQueue
from ._behavior_query import PostgreSQLConnection, StateQuery
from ._behavior_sink import SinkSnapshot, _Sink, _identifier, _request_id
from ._behavior_values import _DefinitionConflict
from ._values import MISSING
from .behavior import BehaviorRecorder, _Scenario


__all__ = ["Adapters", "StateQuery", "SinkSnapshot"]


# Each source owns an independent population. Application fields never select
# these identities, the event vocabulary, the witness or the metric definitions.
_METRICS = {
    "http": ("http.attempt",),
    "state": ("state.rows",),
    "business": ("sink.receipt", "sink.effect"),
    "db": ("db.begin", "db.commit", "db.rollback"),
    "messaging": ("messaging.enqueue", "messaging.consume", "messaging.ack", "messaging.error"),
}
_CAPTURE_ERRORS = (RuntimeError, ValueError, sqlite3.Error, OSError)


class _Window:
    def __init__(self, setup, family, inputs, barrier, predicate):
        self.scenario = setup._scenario
        self.family = family
        self.source = "adapter.sink" if family == "business" else "adapter." + family
        self.limit = setup._limit
        self.sampled = setup._sampled
        self.predicate = predicate
        self.expected = inputs
        self.available = set()
        self.reason = None
        self.lost = 0
        self.events = []
        self.dependencies = {}
        self.terminal = None
        self.counts = dict.fromkeys(_METRICS[family], 0)
        self._lock = RLock()
        self._closed = False
        self._messages = {}
        self.http_subjects = None
        self._approved = {}
        self._pending = None
        self.sink = None
        if self.scenario is None:
            return
        try:
            start = datetime.now(timezone.utc)
            self.coverage = self.scenario.declare_coverage(
                source_id=self.source, family=family, population={"subject": "execution", "scope": "fixture"},
                predicate=predicate, window_start=start, window_end=start + timedelta(days=1),
                expected_inputs=inputs, terminal_barrier=barrier,
            )
            self.subject = None if family in ("db", "http") else self.scenario.record_object(family + ".subject")
        except _CAPTURE_ERRORS:
            self.scenario = None
            self.reason = "capture_unavailable"

    def partial(self, reason, *, lost=0):
        with self._lock:
            if not self._closed:
                self.reason = self.reason or reason
                self.lost = min(self.lost + lost, 2**63 - 1)

    def _observe(self, kind, fields, *, payload=MISSING, receipt=False, slot=None):
        terminal = receipt and slot is None
        observation = BehaviorObservation(
            uuid4().hex, payload=payload, coverage=self.coverage if receipt else None, input_id=slot,
            loss_count=self.lost if terminal else 0, sampled=self.sampled if terminal else False,
        )
        return self.scenario._record_source_event(
            self.source, self.family, kind, 1, "adapters", "observed", "boundary_adapter",
            observation, defer=False, producer_id=self.source, adapter=fields,
        )

    def _http_subject(self, headers):
        # Match only the fixture's explicit mapping. Never retain headers,
        # lookup values or labels in an event, object key or operation.
        header, approved = self.http_subjects
        request = _request_id(headers, header)
        if request in approved:
            label = approved[request]
            if label not in self._approved:
                self._approved[label] = self.scenario.record_object("http.subject")
            return self._approved[label]
        self.partial("subject_unresolved")
        return None

    def _link_subject(self, event, kind, headers, pending):
        subject = self.subject
        qualifier = "subject"
        if self.family == "http" and self.http_subjects is None:
            if self.subject is None:
                self.subject = self.scenario.record_object("http.client")
            subject, qualifier = self.subject, "client"
        if kind in ("http.start", "db.begin"):
            if pending is not None:
                self.partial("request_untracked" if self.family == "http" else "commit_boundary_unverified")
            if kind == "db.begin":
                subject = self.scenario.record_object("transaction")
            elif self.http_subjects is not None:
                subject = self._http_subject(headers)
        elif self.family in ("http", "db"):
            if pending is None:
                self.partial("request_untracked" if self.family == "http" else "commit_boundary_unverified")
                return
            begin, subject = pending
            if self.family == "db":
                self.scenario.link_events(begin, event, witness=event, relation="parent", qualifier="transaction")
        if subject is not None:
            self.scenario.link_event_object(event, subject, qualifier=qualifier)
        if kind in ("http.start", "db.begin"):
            self._pending = (event, subject)

    def event(self, kind, *, payload=MISSING, headers=None, **fields):
        with self._lock:
            if self.scenario is None or self._closed:
                return
            # Consume the previous start at the native boundary, even when this
            # event cannot be admitted. Only a witnessed start can arm a pair.
            pending, self._pending = self._pending, None
            if len(self.events) >= self.limit:
                self.partial("event_limit", lost=1)
                return
            try:
                event = self._observe(kind, fields, payload=payload)
                self.events.append(event.event_id)
                self._link_subject(event, kind, headers, pending)
                if kind in self.counts:
                    self.counts[kind] += 1
                if kind == "http.attempt" and pending is not None:
                    self._http_operation(pending[0].event_id, event, fields)
                if self.family == "messaging" and fields.get("message") is not None:
                    number = fields["message"]
                    if number not in self._messages:
                        self._messages[number] = self.scenario.record_object("message")
                    self.scenario.link_event_object(event, self._messages[number], qualifier="message")
                return event
            except _CAPTURE_ERRORS:
                self.partial("capture_failed", lost=1)

    def _http_operation(self, start, event, fields):
        if self.sink is not None:
            self.sink.attempt(event)
        error = fields["error"]
        status = "timeout" if error == "timeout" else "exception" if error else "returned"
        exception = "TimeoutError" if error == "timeout" else error
        with self.scenario._write() as connection:
            if error == "incomplete":
                connection.execute(
                    "INSERT INTO operations(run_id,execution_id,operation_id,kind,start_event_id,started_at,status) "
                    "SELECT run_id,execution_id,?,'http',event_id,observed_at,'incomplete' FROM events "
                    "WHERE run_id=? AND execution_id=? AND event_id=?",
                    (uuid4().hex, event._run_id, event._execution_id, start),
                )
                return
            connection.execute(
                "INSERT INTO operations (run_id,execution_id,operation_id,kind,start_event_id,end_event_id,"
                "started_at,ended_at,elapsed_ns,status,native_outcome,exception_type) "
                "SELECT a.run_id,a.execution_id,?,'http',a.event_id,b.event_id,a.observed_at,b.observed_at,?,?,?,? "
                "FROM events a JOIN events b USING(run_id,execution_id) "
                "WHERE a.run_id=? AND a.execution_id=? AND a.event_id=? AND b.event_id=?",
                (uuid4().hex, fields["elapsed_ns"], status, error or str(fields["status"]),
                 exception, event._run_id, event._execution_id, start, event.event_id),
            )

    def close(self):
        with self._lock:
            self._closed = True
            if self.scenario is None:
                return
            try:
                self._seal()
            except _CAPTURE_ERRORS:
                self.reason = "capture_failed"

    def _seal(self):
        for slot in self.expected:
            if slot in self.available:
                self._observe(self.family + ".input", {}, receipt=True, slot=slot)
        # The declared maximum is only an upper bound. End this window at
        # fixture teardown, after the last eligible receipt and before sealing.
        with self.scenario._write() as connection:
            connection.execute(
                "UPDATE coverage SET window_end=min(window_end,?) WHERE coverage_id=?",
                (datetime.now(timezone.utc).isoformat(), self.coverage.coverage_id),
            )
        lineage = {"events": self.events, "dependencies": self.dependencies}
        terminal = self._observe(self.family + ".closed", lineage, receipt=True)
        self.terminal = terminal.event_id
        try:
            self.reason = self.scenario._complete_coverage(
                self.coverage, terminal, self.lost, self.sampled, self.reason, counts=self.counts,
            )
        except _DefinitionConflict:
            # The count transaction rolled back. Retain the earlier manual
            # definition and mark this source open without claiming its totals.
            self.reason = self.scenario._complete_coverage(
                self.coverage, terminal, self.lost, self.sampled, "definition_conflict", counts={},
            )


class Adapters:
    """Bind sources once during function-fixture setup or under the owning recorder.

    Pass None when pytest capture is off. Only pass the returned clients to
    the application. An exclusive binding asserts the harness controls all
    clients/connections/consumers in the declared population.
    """

    def __init__(self, scenario: _Scenario | None, *, recorder: BehaviorRecorder | None = None,
                 max_events: int = 256, sampled: bool = False):
        if type(max_events) is not int or not 1 <= max_events <= 512 or type(sampled) is not bool:
            raise ValueError("invalid adapter limits")
        if scenario is not None:
            if recorder is None:
                if not scenario._pytest_attempt or scenario._capture_phase() != "setup":
                    raise ValueError("bind adapters in fixture setup or supply the owning recorder")
            elif recorder is not scenario._recorder:
                raise ValueError("adapter binding belongs to another recorder")
            scenario._require_active()
        self._scenario = scenario
        self._fixture = recorder is None
        self._limit = max_events
        self._sampled = sampled
        self._active = False
        self._windows = {}
        self._bindings = {}
        self._query = None
        self._target = None

    def __enter__(self):
        if self._active or self._windows:
            raise ValueError("use fresh adapters for each execution")
        self._active = True
        return self

    def _window(self, family, inputs, barrier, predicate):
        if not self._active or family in self._windows:
            raise ValueError("bind each source once inside the adapter context")
        if self._scenario is not None:
            self._scenario._require_active()
            if self._fixture and self._scenario._capture_phase() != "setup":
                raise ValueError("bind adapters only during this attempt's fixture setup")
            with self._scenario._recorder._state_lock:
                if family in self._scenario._adapter_sources:
                    raise ValueError("adapter source already bound for this execution")
                self._scenario._adapter_sources.add(family)
        window = _Window(self, family, inputs, barrier, predicate)
        self._windows[family] = window
        return window

    def _bind(self, family, source, wrapper, exclusive, *, exposed=None):
        expected = ["exclusive", "lifecycle"]
        if family == "http":
            expected.append("exposed")
        if family == "messaging":
            expected.append("drain")
        barrier = "worker_drain" if family == "messaging" else "fixture_close"
        window = self._window(family, expected, barrier, {"boundary": family})
        if exclusive is True:
            window.available.add("exclusive")
        else:
            window.partial("outside_source")
        if family == "http":
            if exposed is True:
                window.available.add("exposed")
            else:
                window.partial("hidden_retries")
        binding = source if self._scenario is None and family != "messaging" else wrapper(source, window)
        self._bindings[family] = binding
        return binding

    def http(self, client, *, exclusive=False, exposed=False, request_header=None, subjects=None):
        """Optionally map a designated request header's values to setup-approved local subjects."""
        if subjects is not None or request_header is not None:
            if (not _identifier(request_header) or len(request_header) > 128 or type(subjects) is not dict
                    or not 1 <= len(subjects) <= self._limit
                    or not all(_identifier(key) and _identifier(value) for key, value in subjects.items())):
                raise ValueError("provide a bounded request header and approved subject mapping")
        binding = self._bind("http", client, HTTPClient, exclusive, exposed=exposed)
        if subjects is not None:
            self._windows["http"].http_subjects = (request_header.lower(), subjects.copy())
        return binding

    def sqlite(self, connection, *, exclusive=False, database=None):
        """Observe outer boundaries on one stdlib SQLite connection."""
        binding = self._bind("db", connection, SQLiteConnection, exclusive)
        if self._scenario is not None and isinstance(database, (str, os.PathLike)):
            try:
                self._target = os.stat(database)
            except (OSError, TypeError, ValueError):
                pass
        return binding

    def postgresql(self, connection, *, exclusive=False, database=None):
        """Observe explicit psycopg transaction boundaries on one application connection."""
        binding = self._bind("db", connection, PostgreSQLConnection, exclusive)
        self._target = database
        return binding

    def state(self, query: StateQuery, *, require_worker=False):
        """Request a bounded committed-state snapshot at fixture teardown."""
        if type(query) is not StateQuery or type(require_worker) is not bool:
            raise ValueError("state requires a static query and a boolean worker requirement")
        inputs = ["subject", "commit", "snapshot"]
        if require_worker or "messaging" in self._windows:
            inputs.append("drain")
        predicate = {"dialect": query.dialect, "table": query.table, "column": query.column,
                     "comparison": "equals", "limit": query.limit}
        self._window("state", inputs, "committed_snapshot", predicate)
        self._query = query

    def _read_state(self, window):
        binding = self._bindings.get("db")
        query = self._query
        if binding is None:
            return window.partial("commit_boundary_unverified")
        if isinstance(binding, PostgreSQLConnection) != (query.dialect == "postgresql"):
            return window.partial("unsupported_db_mode")
        database = self._windows["db"]
        if database.reason == "unsupported_db_mode":
            return window.partial("unsupported_db_mode")
        reason = query.mode_reason(application=binding.connection)
        if reason is not None:
            return window.partial(reason)
        if query.dialect == "sqlite":
            if self._target is None or not os.path.samestat(self._target, os.stat(query.database)):
                return window.partial("unsupported_db_mode")
        elif self._target is not None and self._target != query.database:
            return window.partial("unsupported_db_mode")
        window.available.add("subject")
        if database.reason or not database.terminal or not binding.committed or not database.counts["db.commit"]:
            return window.partial("commit_boundary_unverified")
        window.available.add("commit")
        window.dependencies["commit"] = database.terminal
        worker = self._windows.get("messaging")
        if worker or "drain" in window.expected:
            if not worker or worker.reason or not worker.terminal or not self._bindings["messaging"].drained:
                return window.partial("worker_incomplete")
            window.available.add("drain")
            window.dependencies["drain"] = worker.terminal
        result = query.read(application=binding.connection, target=self._target)
        if result.reason is not None:
            return window.partial(result.reason)
        event = window.event("state.snapshot", rows=result.count)
        if event is not None:
            window.available.add("snapshot")
            window.counts["state.rows"] = result.count
            if type(query.subject) is str:
                window.scenario.correlate(window.subject, event, namespace="state", key=query.subject)

    def sink(self, read, *, subject, request_header):
        """Bind a harness-owned committed-state reader to this execution's HTTP client."""
        if "http" not in self._bindings or not callable(read) or not _identifier(subject):
            raise ValueError("sink requires a bound HTTP client, reader and scoped subject")
        if not _identifier(request_header) or len(request_header) > 128:
            raise ValueError("sink requires a bounded request header name")
        inputs = ["http", "receipts", "committed_state", "terminal"]
        window = self._window("business", inputs, "sink_terminal", {"scope": "simulated"})
        if window.scenario is not None:
            sink = _Sink(window, read, subject, request_header)
            self._windows["http"].sink = sink
            self._bindings["http"]._correlate = sink.request

    def queue(self, queue, *, exclusive=False):
        """Wrap a Queue and use its worker(handler) callable for each delivery."""
        if self._query is not None and "drain" not in self._windows["state"].expected:
            raise ValueError("declare the queue before state or set require_worker=True")
        return self._bind("messaging", queue, WorkerQueue, exclusive)

    def __exit__(self, *exc):
        self._active = False
        if self._scenario is None:
            return
        for family, binding in self._bindings.items():
            window = self._windows[family]
            try:
                binding.finish()
                window.available.add("lifecycle")
                if family == "messaging" and binding.drained:
                    window.available.add("drain")
            except Exception:
                window.partial("boundary_unverified")
            window.close()
        if self._query is not None and self._windows["state"].scenario is not None:
            window = self._windows["state"]
            try:
                self._read_state(window)
            except Exception:
                window.partial("state_read_failed")
            window.close()
        if "business" in self._windows:
            window = self._windows["business"]
            http = self._windows["http"]
            if http.sink is not None:
                self._bindings["http"]._correlate = None
                http.sink.finish(http)
                http.sink = None
            window.close()
