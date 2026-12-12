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
            if self.path == "/slow":
                Event().wait(0.25)
                self.send_response(204)
                self.end_headers()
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


def _request_with_timeout(client):
    outcomes = []
    for timeout in (0.05, 3):
        client.timeout = timeout
        client.request("POST", "/slow")
        try:
            with client.getresponse() as response:
                outcomes.append(response.status)
        except TimeoutError as exc:
            outcomes.append(type(exc).__name__)
        finally:
            client.close()
    return outcomes


def test_behavior_http_settings_and_native_timeout(tmp_path, service):
    address, received = service
    path = tmp_path / "timeout.sqlite"
    pairs = {}
    for mode in ("off", "on"):
        received.clear()
        with closing(HTTPConnection(*address, timeout=5)) as raw:
            with _capture(path) if mode == "on" else Adapters(None) as setup:
                client = setup.http(raw, exclusive=True, exposed=True)
                result = _request_with_timeout(client)
            pairs[mode] = {"body_sha256": sha256(getsource(_request_with_timeout).encode()).hexdigest(),
                           "outcomes": result, "requests": received.copy(), "timeout": raw.timeout}
    (tmp_path / "http-comparison.json").write_text(json.dumps(pairs))
    assert pairs["off"]["outcomes"] == ["TimeoutError", 204]
    assert pairs["on"] == pairs["off"]
    assert pairs["on"]["requests"] == ["/slow", "/slow"] and pairs["on"]["timeout"] == 3
    with _reopen(path) as db:
        assert _counts(db)["http.attempt"] == ("present", 2)
        attempts = _events(db, "http.attempt")
        assert [(a["status"], a["error"]) for a in attempts] == [(None, "timeout"), (204, None)]
        assert all(type(a["elapsed_ns"]) is int and a["elapsed_ns"] > 0 for a in attempts)
        assert db.execute(
            "SELECT status, native_outcome, exception_type FROM operations ORDER BY started_at"
        ).fetchall() == [("timeout", "timeout", "TimeoutError"), ("returned", "204", None)]


def _post_requests(client):
    result = []
    for request in ("first", "again", "independent"):
        client.request("POST", "/accept?key=" + _PRIVATE, headers={"X-Request-ID": request})
        with client.getresponse() as response:
            result.append(response.status)
    return result


@pytest.mark.parametrize("complete", [True, False])
def test_behavior_http_approved_subjects(tmp_path, service, complete):
    address, received = service
    path = tmp_path / "subjects.sqlite"
    approved = {"first": _PRIVATE, "again": _PRIVATE}
    if complete:
        approved["independent"] = "unrelated"
    pairs = {}
    for mode in ("off", "on"):
        received.clear()
        with closing(HTTPConnection(*address, timeout=3)) as raw:
            with _capture(path) if mode == "on" else Adapters(None) as setup:
                mapping = approved.copy()
                client = setup.http(raw, exclusive=True, exposed=True,
                                    request_header="x-request-id", subjects=mapping)
                mapping.clear()
                result = _post_requests(client)
            pairs[mode] = {"body_sha256": sha256(getsource(_post_requests).encode()).hexdigest(),
                           "statuses": result, "requests": received.copy()}
    (tmp_path / "subjects-comparison.json").write_text(json.dumps(pairs))
    assert pairs["on"] == pairs["off"]
    assert pairs["on"]["statuses"] == [201, 201, 201]
    assert pairs["on"]["requests"] == ["/accept"] * 3
    with _reopen(path) as db:
        links = db.execute(
            "SELECT a.object_id, b.object_id FROM operations o "
            "LEFT JOIN event_objects a ON o.start_event_id=a.event_id AND a.qualifier='subject' "
            "LEFT JOIN event_objects b ON o.end_event_id=b.event_id AND b.qualifier='subject' "
            "WHERE o.kind='http' ORDER BY o.started_at"
        ).fetchall()
        assert len(links) == 3 and all(start == end for start, end in links)
        first, retry, other = (start for start, end in links)
        assert first and first == retry
        assert len(_events(db, "http.attempt")) == 3
        if complete:
            assert other and other != first
            assert _counts(db)["http.attempt"] == ("present", 3)
        else:
            assert other is None and _counts(db)["http.attempt"] == ("missing", None)
            assert db.execute("SELECT reason FROM coverage").fetchone() == ("subject_unresolved",)
    assert b"/accept?key=" not in path.read_bytes() and b"unrelated" not in path.read_bytes()


def _change_settings(db):
    cursor = db.cursor()
    db.row_factory = sqlite3.Row
    inherited = db.execute("SELECT 1 AS n").fetchone()
    cursor.row_factory = sqlite3.Row
    chosen = cursor.execute("SELECT 2 AS n").fetchone()
    cursor.execute("INSERT INTO ledger VALUES ('discard')")
    db.rollback()
    db.execute("INSERT INTO ledger VALUES ('survive')")
    active = db.in_transaction
    db.isolation_level = None
    return {"rows": [[type(row).__name__, row[0]] for row in (inherited, chosen)],
            "transactions": [active, db.in_transaction]}


def test_behavior_sqlite_settings_preserve_native_commit(tmp_path):
    path = tmp_path / "settings.sqlite"
    pairs = {}
    for mode in ("off", "on"):
        ledger = tmp_path / f"{mode}.db"
        with closing(sqlite3.connect(ledger)) as raw:
            raw.execute("CREATE TABLE ledger(item TEXT)")
            with _capture(path) if mode == "on" else Adapters(None) as setup:
                db = setup.sqlite(raw, exclusive=True)
                result = _change_settings(db)
            result.update(isolation=raw.isolation_level, factory=raw.row_factory is sqlite3.Row,
                          body_sha256=sha256(getsource(_change_settings).encode()).hexdigest())
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as reader:
            result["durable"] = [row[0] for row in reader.execute("SELECT item FROM ledger")]
        pairs[mode] = result
    (tmp_path / "sqlite-settings-comparison.json").write_text(json.dumps(pairs))
    assert pairs["off"]["rows"] == [["Row", 1], ["Row", 2]]
    assert pairs["off"]["durable"] == ["survive"] and pairs["off"]["transactions"] == [True, False]
    assert pairs["off"]["factory"] and pairs["off"]["isolation"] is None
    assert pairs["on"] == pairs["off"]
    with _reopen(path) as db:
        assert _counts(db) == {"db.begin": ("present", 2), "db.commit": ("present", 1),
                               "db.rollback": ("present", 1)}


def test_behavior_sqlite_outer_transaction_links(tmp_path):
    path = tmp_path / "links.sqlite"
    with closing(sqlite3.connect(tmp_path / "ledger.db")) as raw, _capture(path) as setup:
        connection = setup.sqlite(raw, exclusive=True)
        connection.execute("CREATE TABLE ledger(item TEXT)")
        connection.execute("INSERT INTO ledger VALUES ('discard')")
        connection.rollback()
        with connection:
            connection.execute("INSERT INTO ledger VALUES ('later')")
    with _reopen(path) as db:
        events = db.execute(
            "SELECT kind,object_id FROM events JOIN event_objects USING(event_id) "
            "WHERE kind IN ('db.begin','db.commit','db.rollback') ORDER BY monotonic_ns"
        ).fetchall()
        assert [kind for kind, _ in events] == ["db.begin", "db.rollback", "db.begin", "db.commit"]
        first, abort, second, commit = [obj for _, obj in events]
        assert first == abort and second == commit and first != second
        assert db.execute(
            "SELECT a.kind,b.kind FROM event_edges e JOIN events a ON a.event_id=e.source_event_id "
            "JOIN events b ON b.event_id=e.target_event_id WHERE e.witness_event_id=b.event_id "
            "AND e.qualifier='transaction' ORDER BY a.monotonic_ns"
        ).fetchall() == [("db.begin", "db.rollback"), ("db.begin", "db.commit")]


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


def _queue_batch(jobs, worker, first, second, paused, resume, case):
    handled = []

    def accept(item):
        assert item is first
        handled.append("accepted")
        return "ok"

    def reject(item):
        assert item is second
        handled.append("rejected")
        raise ValueError(_PRIVATE)

    with ThreadPoolExecutor(max_workers=2) as pool:
        if case == "producers":
            put = pool.submit(jobs.put, first)
            try:
                assert paused.wait(5)
                pool.submit(jobs.put, second).result(timeout=5)
            finally:
                resume.set()
            put.result(timeout=5)
        else:
            jobs.put(first)
            jobs.put(second)
        success = pool.submit(worker(accept))
        try:
            if case in ("consumers", "distinct"):
                assert paused.wait(5)
            else:
                assert success.result(timeout=5) == "ok"
            with pytest.raises(ValueError) as error:
                pool.submit(worker(reject)).result(timeout=5)
            assert str(error.value) == _PRIVATE
        finally:
            resume.set()
        assert success.result(timeout=5) == "ok"
    assert jobs.unfinished_tasks == 0
    jobs.join()
    return {"handled": handled, "unfinished": jobs.unfinished_tasks, "error": type(error.value).__name__}


@pytest.mark.parametrize("case", ["consumers", "distinct", "sequential", "producers"])
def test_behavior_queue_delivery_identity_under_overlap(tmp_path, case):
    path = tmp_path / "overlap.sqlite"
    comparison = {}
    for mode in ("off", "on"):
        raw, paused, resume = Queue(), Event(), Event()
        first = [_PRIVATE]
        second = first.copy() if case == "distinct" else first
        native_get, native_put = raw.get, raw.put

        def pause_first():
            if not paused.is_set():
                paused.set()
                assert resume.wait(5)

        def get():
            item = native_get(timeout=5)
            pause_first()
            return item

        def put(item):
            pause_first()
            native_put(item)

        def native_worker(handler):
            def run():
                item = raw.get()
                try:
                    return handler(item)
                finally:
                    raw.task_done()
            return run

        if case in ("consumers", "distinct"):
            # The second handler fails before the first pop returns to the observer.
            raw.get = get
        if case == "producers":
            raw.put = put
        with _capture(path) if mode == "on" else nullcontext(None) as setup:
            jobs = setup.queue(raw, exclusive=True) if setup else raw
            worker = jobs.worker if setup else native_worker
            outcome = _queue_batch(jobs, worker, first, second, paused, resume, case)
            outcome["body_sha256"] = sha256(getsource(_queue_batch).encode()).hexdigest()
            comparison[mode] = outcome

    assert comparison["off"] == comparison["on"]
    reversed_order = case in ("consumers", "distinct")
    assert outcome["handled"] == (["rejected", "accepted"] if reversed_order else ["accepted", "rejected"])
    (tmp_path / "queue-comparison.json").write_text(json.dumps(comparison))
    with _reopen(path) as db:
        links = db.execute(
            "SELECT kind, json_extract(details_json, '$.adapter.message'), object_id FROM events "
            "LEFT JOIN (SELECT * FROM event_objects WHERE qualifier='message') USING(run_id, execution_id, event_id) "
            "WHERE kind IN ('messaging.enqueue','messaging.consume','messaging.error','messaging.ack') "
            "ORDER BY monotonic_ns"
        ).fetchall()
        enqueued = [(number, obj) for kind, number, obj in links if kind == "messaging.enqueue"]
        assert len(enqueued) == 2 and all(enqueued[0][i] != enqueued[1][i] for i in (0, 1))
        ambiguous = case in ("consumers", "producers")
        order = enqueued[::-1] if reversed_order else enqueued
        for kind, expected in (("enqueue", enqueued), ("consume", order), ("ack", order), ("error", [enqueued[1]])):
            key = "messaging." + kind
            actual = [(number, obj) for name, number, obj in links if name == key]
            assert actual == ([(None, None)] * len(expected) if ambiguous and kind != "enqueue" else expected)
            assert _counts(db)[key] == (("missing", None) if ambiguous else ("present", len(expected)))
        assert db.execute("SELECT status, reason FROM coverage").fetchone() == (
            ("partial", "delivery_ambiguous") if ambiguous else ("complete", None)
        )


@contextmanager
def _pressure(path, monkeypatch, drops):
    # Hold a real deferred write in the only slot for the chosen boundaries.
    # Wait for its commit before letting the next occurrence reach admission.
    seen = {}
    with BehaviorRecorder(path, max_pending_items=1) as recorder, recorder.scenario("pressure") as execution:
        submit = execution._record_source_event

        def compete(source, family, kind, *args, **kwargs):
            seen[kind] = seen.get(kind, 0) + 1
            if (kind, seen[kind]) not in drops:
                return submit(source, family, kind, *args, **kwargs)
            with recorder._write_lock:
                busy = execution.business_event("fixture.busy", source_id="fixture", component="setup",
                                                source_event_id=kind, defer=True)
                assert busy.state == "pending"
                kwargs["defer"] = True
                rejected = submit(source, family, kind, *args, **kwargs)
            assert busy.result(5).event_id
            assert rejected.state == "rejected" and rejected.reason == "queue_items"
            return rejected.result(5)

        monkeypatch.setattr(execution, "_record_source_event", compete)
        with Adapters(execution, recorder=recorder) as setup:
            yield setup
        assert recorder.loss_counts == {"queue_items": len(drops)}


def _partial_pairs(db, family, drops):
    assert db.execute("SELECT close_state FROM runs").fetchone() == ("incomplete",)
    assert db.execute("SELECT status,reason,loss_count FROM coverage").fetchone() == (
        "partial", "lost_inputs", len(drops),
    )
    assert db.execute("SELECT count(*) FROM events WHERE kind='fixture.busy'").fetchone() == (len(drops),)
    assert _counts(db) and set(_counts(db).values()) == {("missing", None)}
    return db.execute(
        "SELECT kind,event_id,object_id FROM events LEFT JOIN event_objects USING(run_id,execution_id,event_id) "
        "WHERE family=? AND kind IN ('http.start','http.attempt','db.begin','db.rollback','db.commit') "
        "ORDER BY monotonic_ns", (family,)
    ).fetchall()


def _send_batch(client):
    statuses = []
    for name, route in (("a", "/accept"), ("b", "/retry"), ("c", "/accept"), ("d", "/retry")):
        client.request("POST", route, headers={"X-Request-ID": name})
        with client.getresponse() as response:
            statuses.append(response.status)
    return statuses


@pytest.mark.parametrize("lose_response", [False, True])
def test_http_writer_pressure_cannot_join_requests(tmp_path, service, monkeypatch, lose_response):
    address, received = service
    path = tmp_path / "http-loss.sqlite"
    drops = {("http.start", 3)}
    if lose_response:
        drops.add(("http.attempt", 2))
    pair = {}
    for mode in ("off", "on"):
        received.clear()
        with closing(HTTPConnection(*address, timeout=5)) as native:
            with _pressure(path, monkeypatch, drops) if mode == "on" else Adapters(None) as setup:
                client = setup.http(native, exclusive=True, exposed=True, request_header="X-Request-ID",
                                    subjects={"a": "first", "b": "second", "c": "third", "d": "first"})
                statuses = _send_batch(client)
        pair[mode] = {"body_sha256": sha256(getsource(_send_batch).encode()).hexdigest(),
                      "wire": received.copy(), "statuses": statuses}
    (tmp_path / "pressure-native.json").write_text(json.dumps(pair))
    assert pair["off"] == pair["on"]
    assert statuses == [201, 503, 201, 503] and received == ["/accept", "/retry"] * 2
    with _reopen(path) as db:
        rows = _partial_pairs(db, "http", drops)
        expected = ["http.start", "http.attempt"] * 4
        del expected[4]
        if lose_response:
            del expected[3]
        assert [kind for kind, _, _ in rows] == expected
        linked = [(rows[0][1], rows[1][1], "201"), (rows[-2][1], rows[-1][1], "503")]
        if not lose_response:
            linked.insert(1, (rows[2][1], rows[3][1], "503"))
            assert rows[2][2] == rows[3][2]
        assert db.execute(
            "SELECT start_event_id,end_event_id,native_outcome FROM operations ORDER BY started_at"
        ).fetchall() == linked
        assert rows[0][2] and rows[0][2] == rows[1][2] == rows[-2][2] == rows[-1][2]
        assert rows[2][2] and rows[2][2] != rows[0][2]
        assert rows[-3][2] is None


def _transact_batch(db):
    for item in ("before", "cancelled", "after", "last"):
        db.execute("INSERT INTO ledger VALUES (?)", (item,))
        if item == "cancelled":
            db.rollback()
        else:
            db.commit()
    return db.in_transaction


def test_sqlite_writer_pressure_cannot_join_transactions(tmp_path, monkeypatch):
    path = tmp_path / "db-loss.sqlite"
    drops = {("db.rollback", 1), ("db.begin", 3)}
    pair = {}
    for mode in ("off", "on"):
        ledger = tmp_path / f"{mode}.db"
        with closing(sqlite3.connect(ledger)) as native:
            native.execute("CREATE TABLE ledger(item TEXT)")
            with _pressure(path, monkeypatch, drops) if mode == "on" else Adapters(None) as setup:
                active = _transact_batch(setup.sqlite(native, exclusive=True))
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as owner:
            rows = owner.execute("SELECT item FROM ledger ORDER BY rowid").fetchall()
        pair[mode] = {"body_sha256": sha256(getsource(_transact_batch).encode()).hexdigest(),
                      "active": active, "rows": rows}
    (tmp_path / "pressure-native.json").write_text(json.dumps(pair))
    assert pair["off"] == pair["on"] and not active
    assert rows == [("before",), ("after",), ("last",)]
    with _reopen(path) as db:
        events = _partial_pairs(db, "db", drops)
        assert [kind for kind, _, _ in events] == ["db.begin", "db.commit"] * 3
        edges = db.execute("SELECT source_event_id,target_event_id FROM event_edges").fetchall()
        assert len(edges) == 2 and set(edges) == {(events[i][1], events[i + 1][1]) for i in (0, 4)}
        first, committed, orphan, end, last, finished = [item for _, _, item in events]
        assert first == committed and last == finished
        assert None not in (first, last, orphan) and len({first, last, orphan}) == 3 and end is None
