"""Scoped stdlib boundaries, independent effects and detached readback."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
from hashlib import sha256
from http.client import HTTPConnection, RemoteDisconnected
from http.server import BaseHTTPRequestHandler, HTTPServer
from inspect import getsource
import json
from queue import Full, Queue
import shutil
import sqlite3
from threading import Event, Thread

import pytest

from evidattice.adapters import Adapters
from evidattice.behavior import BehaviorRecorder


_PRIVATE = "synthetic-credential-canary"


@pytest.fixture
def service():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.path.split("?")[0])
            if self.path == "/disconnect":
                self.close_connection = True
                return
            self.send_response(503 if self.path.startswith("/retry") else 201)
            self.end_headers()

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield server.server_address, received
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def _capture(path):
    with BehaviorRecorder(path, deny_values=(_PRIVATE,)) as recorder:
        with recorder.scenario("delivery") as scenario:
            with Adapters(scenario, recorder=recorder) as adapters:
                yield adapters


@contextmanager
def _reopen(path):
    detached = path.with_suffix(".copy")
    shutil.copyfile(path, detached)
    assert _PRIVATE.encode() not in detached.read_bytes()
    with closing(sqlite3.connect(detached.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (7,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        yield db


def _counts(db):
    return {key: (status, value) for key, status, value in db.execute(
        "SELECT metric_key, m.status, value_int FROM measurements m JOIN metric_definitions d "
        "USING (definition_id) WHERE d.namespace='adapter'"
    )}


def _events(db, kind):
    return [json.loads(row[0])["adapter"] for row in db.execute(
        "SELECT details_json FROM events WHERE kind=? AND provenance='observed' "
        "AND witness_class='boundary_adapter' ORDER BY monotonic_ns", (kind,),
    )]


def _deliver(client, connection, jobs, consume):
    statuses = []
    for route in ("/retry", "/accept"):
        client.request("POST", route + "?token=" + _PRIVATE)
        with client.getresponse() as response:
            statuses.append(response.status)
    client.request("POST", "/disconnect")
    with pytest.raises(RemoteDisconnected):
        client.getresponse()
    with connection:
        connection.execute("INSERT INTO ledger VALUES ('saved')")
    cursor = connection.cursor()
    cursor.execute("BEGIN")
    cursor.execute("SAVEPOINT nested")
    cursor.execute("INSERT INTO ledger VALUES (?)", (_PRIVATE,))
    cursor.execute("RELEASE nested")
    connection.rollback()
    jobs.put(_PRIVATE)
    jobs.put("fail")
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(consume).result(timeout=5) == "delivered"
        with pytest.raises(ValueError) as failure:
            pool.submit(consume).result(timeout=5)
        assert str(failure.value) == _PRIVATE
    jobs.join()
    return statuses


def test_behavior_operations_preserve_native_results_and_ownership(tmp_path, service):
    address, received = service
    path = tmp_path / "operations.sqlite"
    comparisons = []
    for enabled in (False, True):
        received.clear()
        handled = []

        def handle(item):
            handled.append(item)
            if item == "fail":
                raise ValueError(_PRIVATE)
            return "delivered"

        queue = Queue()

        def native_worker():
            item = queue.get()
            try:
                return handle(item)
            finally:
                queue.task_done()

        ledger = tmp_path / f"ledger-{enabled}.sqlite"
        with closing(sqlite3.connect(ledger)) as connection, closing(HTTPConnection(*address, timeout=5)) as client:
            connection.execute("CREATE TABLE ledger(item TEXT)")
            with _capture(path) if enabled else nullcontext(None) as adapters:
                db, http, jobs, consume = connection, client, queue, native_worker
                if enabled:
                    db = adapters.sqlite(connection, exclusive=True)
                    http = adapters.http(client, exclusive=True, exposed=True)
                    jobs = adapters.queue(queue, exclusive=True)
                    consume = jobs.worker(handle)
                body_hash = sha256(getsource(_deliver).encode()).hexdigest()
                statuses = _deliver(http, db, jobs, consume)
                assert not connection.in_transaction
        with closing(sqlite3.connect(ledger)) as check:
            assert check.execute("SELECT * FROM ledger").fetchall() == [("saved",)]
        assert handled == [_PRIVATE, "fail"] and queue.unfinished_tasks == 0
        assert received == ["/retry", "/accept", "/disconnect"]
        assert statuses == [503, 201]
        comparisons.append({"body_sha256": body_hash, "received": received.copy(), "statuses": statuses,
                            "native_error": "RemoteDisconnected", "committed_rows": 1,
                            "handler_calls": len(handled), "handler_error": "ValueError"})
    assert comparisons[0] == comparisons[1]
    (tmp_path / "operations-native.json").write_text(json.dumps(dict(zip(("off", "on"), comparisons))))
    with _reopen(path) as db:
        attempts = _events(db, "http.attempt")
        assert [a["status"] for a in attempts] == [503, 201, None]
        assert [a["error"] for a in attempts] == [None, None, "transport"]
        assert all(type(a["elapsed_ns"]) is int and a["elapsed_ns"] >= 0 for a in attempts)
        assert len(_events(db, "http.start")) == 3
        assert sorted(row[0] for row in db.execute("SELECT elapsed_ns FROM operations")) == sorted(
            a["elapsed_ns"] for a in attempts
        )
        assert db.execute("SELECT family, status FROM coverage ORDER BY family").fetchall() == [
            ("db", "complete"), ("http", "complete"), ("messaging", "complete"),
        ]
        expected = {"http.attempt": 3, "db.begin": 2, "db.commit": 1, "db.rollback": 1,
                    "messaging.enqueue": 2, "messaging.consume": 2, "messaging.ack": 2, "messaging.error": 1}
        counts = _counts(db)
        for kind, value in expected.items():
            assert counts[kind] == ("present", value)
            assert len(_events(db, kind)) == value
        enqueued = [event["message"] for event in _events(db, "messaging.enqueue")]
        assert len(set(enqueued)) == 2
        for kind in ("messaging.consume", "messaging.ack"):
            assert [event["message"] for event in _events(db, kind)] == enqueued
        assert _events(db, "messaging.error")[0]["message"] == enqueued[1]
        links = db.execute(
            "SELECT json_extract(details_json, '$.adapter.message'), object_id, count(*) FROM events "
            "JOIN event_objects USING(run_id, execution_id, event_id) JOIN objects USING(run_id, object_id) "
            "WHERE qualifier='message' AND object_type='message' GROUP BY 1, 2 ORDER BY 1"
        ).fetchall()
        assert [row[0] for row in links] == enqueued
        assert len({row[1] for row in links}) == 2 and [row[2] for row in links] == [3, 4]


@pytest.mark.parametrize("case", ["hidden", "outside", "unfinished"])
def test_behavior_http_open_attempt_population(tmp_path, service, case):
    address, received = service
    path = tmp_path / "http.sqlite"

    class RetriesInternally(HTTPConnection):
        def request(self, method, url):
            super().request(method, url)
            with self.getresponse() as response:
                assert response.status == 503
            super().request(method, "/accept")

    factory = RetriesInternally if case == "hidden" else HTTPConnection
    with closing(factory(*address, timeout=5)) as client, _capture(path) as adapters:
        http = adapters.http(client, exclusive=case != "outside", exposed=case != "hidden")
        if case == "outside":
            with closing(HTTPConnection(*address, timeout=5)) as other:
                other.request("POST", "/other")
                other.getresponse().read()
        http.request("POST", "/retry")
        if case != "unfinished":
            assert http.getresponse().status == (201 if case == "hidden" else 503)
        else:
            # Let the peer finish the request while the declared client never calls getresponse.
            with closing(HTTPConnection(*address, timeout=5)) as barrier:
                barrier.request("POST", "/barrier")
                barrier.getresponse().read()
    assert received == {"outside": ["/other", "/retry"], "hidden": ["/retry", "/accept"],
                        "unfinished": ["/retry", "/barrier"]}[case]
    with _reopen(path) as db:
        assert _counts(db)["http.attempt"] == ("missing", None)
        assert len(_events(db, "http.attempt")) == 1
        reason = {"hidden": "hidden_retries", "outside": "outside_source", "unfinished": "response_missing"}
        assert db.execute("SELECT status, reason FROM coverage").fetchall() == [("partial", reason[case])]


@pytest.mark.parametrize("case", ["untracked", "dropped", "unjoined", "timeout", "late"])
def test_behavior_queue_needs_owned_worker_and_proven_drain(tmp_path, case):
    path = tmp_path / "queue.sqlite"
    raw = Queue(maxsize=1)
    started, resume = Event(), Event()

    def handle(item):
        started.set()
        assert resume.wait(5)
        return item

    with ThreadPoolExecutor(max_workers=1) as pool:
        with _capture(path) as adapters:
            queue = adapters.queue(raw, exclusive=True)
            queue.put("work")
            if case == "dropped":
                with pytest.raises(Full):
                    queue.put_nowait("drop")
            if case == "untracked":
                assert raw.get() == "work"
                raw.task_done()
                queue.join()
            elif case == "late":
                future = pool.submit(queue.worker(handle))
                assert started.wait(5)
            elif case == "timeout":
                assert queue.drain(timeout=0) is False
            else:
                assert queue.worker(str)() == "work"
                if case != "unjoined":
                    assert queue.drain(timeout=1)
        if case == "late":
            resume.set()
            assert future.result(timeout=5) == "work"
        if case == "timeout":
            assert raw.get() == "work"
            raw.task_done()
    with _reopen(path) as db:
        assert _counts(db)["messaging.ack"] == ("missing", None)
        status, reason, loss = db.execute("SELECT status, reason, loss_count FROM coverage").fetchone()
        reasons = {"untracked": "worker_untracked", "dropped": "lost_inputs", "unjoined": "drain_missing",
                   "timeout": "drain_failed", "late": "late_consumer"}
        assert (status, reason) == ("partial", reasons[case])
        assert loss == int(case == "dropped")
        if case in ("late", "untracked", "timeout"):
            assert not _events(db, "messaging.ack")


def test_behavior_transactions_require_proven_outer_boundary(tmp_path):
    path = tmp_path / "transactions.sqlite"
    ledger = tmp_path / "application.sqlite"
    with closing(sqlite3.connect(ledger)) as raw:
        raw.execute("CREATE TABLE ledger (item TEXT)")
        with _capture(path) as adapters:
            db = adapters.sqlite(raw, exclusive=True)
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO ledger VALUES ('saved')")
            db.execute("COMMIT")
            assert db.committed
            db.execute("SAVEPOINT fixture")
            db.execute("INSERT INTO ledger VALUES ('private')")
            db.execute("ROLLBACK TO fixture")
            assert not db.committed
        assert raw.in_transaction
        with closing(sqlite3.connect(ledger)) as check:
            assert check.execute("SELECT item FROM ledger").fetchall() == [("saved",)]
        raw.rollback()
    with _reopen(path) as db:
        assert _counts(db)["db.commit"] == ("missing", None)
        assert len(_events(db, "db.commit")) == 1
        assert not _events(db, "db.rollback")
        assert db.execute("SELECT status FROM coverage").fetchall() == [("partial",)]


def test_behavior_other_connection_stays_outside_declared_source(tmp_path):
    path = tmp_path / "transactions.sqlite"
    ledger = tmp_path / "application.sqlite"
    with closing(sqlite3.connect(ledger)) as raw, closing(sqlite3.connect(ledger)) as other:
        raw.execute("CREATE TABLE ledger (item TEXT)")
        with _capture(path) as adapters:
            db = adapters.sqlite(raw)
            db.execute("INSERT INTO ledger VALUES ('here')")
            db.commit()
            other.execute("INSERT INTO ledger VALUES ('there')")
            other.commit()
        assert other.execute("SELECT count(*) FROM ledger").fetchone() == (2,)
    with _reopen(path) as db:
        assert _counts(db)["db.commit"] == ("missing", None)
        assert len(_events(db, "db.commit")) == 1


def test_behavior_waiting_worker_cannot_claim_next_execution(tmp_path):
    path = tmp_path / "retry.sqlite"
    raw, waiting = Queue(), Event()
    native = raw.get

    def wait_for_message():
        waiting.set()
        return native(timeout=5)

    raw.get = wait_for_message
    with BehaviorRecorder(path) as recorder, ThreadPoolExecutor(max_workers=1) as pool:
        with recorder.scenario("delivery") as first, Adapters(first, recorder=recorder) as setup:
            queue = setup.queue(raw, exclusive=True)
            future = pool.submit(queue.worker(str))
            assert waiting.wait(5)
            queue.join()
        with recorder.scenario("delivery") as retry, Adapters(retry, recorder=recorder) as setup:
            queue = setup.queue(Queue(), exclusive=True)
            raw.put("late")
            assert future.result(timeout=5) == "late"
            queue.put_nowait("current")
            assert queue.worker(str)() == "current"
            assert queue.drain(timeout=1)
    with _reopen(path) as db:
        assert dict(db.execute("SELECT execution_id, status FROM coverage")) == {
            first.execution_id: "partial", retry.execution_id: "complete",
        }
        assert db.execute("SELECT execution_id FROM events WHERE kind='messaging.ack'").fetchall() == [
            (retry.execution_id,),
        ]


def test_behavior_worker_join_cannot_seal_pending_producer(tmp_path):
    path = tmp_path / "producer.sqlite"
    raw, queued, resume = Queue(), Event(), Event()
    native = raw.put

    def put_in_progress(*args, **kwargs):
        native(*args, **kwargs)
        queued.set()
        assert resume.wait(5)

    raw.put = put_in_progress
    with ThreadPoolExecutor(max_workers=1) as pool:
        with _capture(path) as adapters:
            jobs = adapters.queue(raw, exclusive=True)
            future = pool.submit(jobs.put, "work")
            assert queued.wait(5)
            assert jobs.worker(str)() == "work"
            jobs.join()
        resume.set()
        future.result(timeout=5)
    with _reopen(path) as db:
        assert _counts(db)["messaging.enqueue"] == ("missing", None)
        assert db.execute("SELECT status, reason FROM coverage").fetchone() == ("partial", "pending_producer")


def test_behavior_autocommit_write_invalidates_previous_boundary(tmp_path):
    path = tmp_path / "autocommit.sqlite"
    ledger = tmp_path / "application.sqlite"
    with closing(sqlite3.connect(ledger, isolation_level=None)) as raw:
        raw.execute("CREATE TABLE ledger(item TEXT)")
        with _capture(path) as adapters:
            db = adapters.sqlite(raw, exclusive=True)
            db.execute("BEGIN")
            db.execute("INSERT INTO ledger VALUES ('first')")
            db.execute("COMMIT")
            assert db.committed
            db.execute("INSERT INTO ledger VALUES ('later')")
        assert raw.execute("SELECT count(*) FROM ledger").fetchone() == (2,)
    with _reopen(path) as db:
        assert _counts(db)["db.commit"] == ("missing", None)
        assert db.execute("SELECT reason FROM coverage").fetchone() == ("commit_boundary_unverified",)


def test_behavior_failed_sqlite_insert_retains_begin_and_rollback(tmp_path):
    path = tmp_path / "rollback.sqlite"
    with closing(sqlite3.connect(tmp_path / "application.sqlite")) as raw:
        raw.execute("CREATE TABLE ledger(item TEXT NOT NULL)")
        with _capture(path) as adapters:
            db = adapters.sqlite(raw, exclusive=True)
            with pytest.raises(sqlite3.IntegrityError):
                with db:
                    db.execute("INSERT INTO ledger VALUES (NULL)")
        assert not raw.in_transaction
        assert raw.execute("SELECT count(*) FROM ledger").fetchone() == (0,)
    with _reopen(path) as db:
        assert _counts(db) == {"db.begin": ("present", 1), "db.commit": ("present", 0),
                               "db.rollback": ("present", 1)}
