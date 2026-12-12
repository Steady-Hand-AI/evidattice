"""Check independent local adapter evidence through a detached behavior recording."""
from contextlib import closing
from importlib.resources import files
import json
import os
import sqlite3

import pytest

from evidattice import inspect
from evidattice.behavior import BehaviorRecorder
from tests.test_pytest_scope import _portable_read


def _counts(reader):
    return dict(reader.execute(
        "SELECT metric_key, value_int FROM measurements JOIN metric_definitions USING(definition_id) "
        "WHERE namespace='adapter' AND origin='observed'"
    ))


def test_adapter_authority_typed_lineage_and_manual_neighbor(tmp_path):
    from evidattice.adapters import Adapters

    path = tmp_path / "adapter.sqlite"
    with BehaviorRecorder(path) as recorder, closing(sqlite3.connect(":memory:")) as connection:
        with recorder.scenario("example") as execution:
            execution.measure("db.commit", 41, value_type="int")
            with pytest.raises(ValueError):
                Adapters(execution)
            with Adapters(execution, recorder=recorder) as capture:
                database = capture.sqlite(connection, exclusive=True)
                database.execute("CREATE TABLE local (n)")
                database.execute("INSERT INTO local VALUES (1)")
                database.commit()
                database.execute("INSERT INTO local VALUES (2)")
                database.rollback()
                assert connection.execute("SELECT * FROM local").fetchall() == [(1,)]
            with pytest.raises(ValueError):
                with Adapters(execution, recorder=recorder) as second:
                    second.sqlite(connection, exclusive=True)
    with _portable_read(path, tmp_path / "detached") as reader:
        assert _counts(reader) == {"db.begin": 2, "db.commit": 1, "db.rollback": 1}
        assert reader.execute("SELECT value_int FROM measurements WHERE origin='declared'").fetchall() == [(41,)]
        row, = reader.execute("SELECT status, expected_inputs_json, available_inputs_json, completion_event_id, "
                              "loss_count, reason, sampling_json FROM coverage")
        assert row[0] == "complete" and json.loads(row[1]) == json.loads(row[2]) and json.loads(row[1])
        assert row[4:6] == (0, None) and json.loads(row[6]) == {"sampled": False}
        terminal = row[3]
        observed = reader.execute(
            "SELECT m.witness_event_id, m.source_id, m.subject_id=m.execution_id, m.value_type, d.scale, "
            "d.grain, d.witness_json, d.definition_hash, m.status, e.details_json "
            "FROM measurements m JOIN metric_definitions d USING(definition_id) "
            "JOIN events e ON e.event_id=m.witness_event_id WHERE d.namespace='adapter'"
        ).fetchall()
        assert len(observed) == 3
        for fact in observed:
            assert fact[:6] == (terminal, "adapter.db", 1, "int", "count", "execution")
            assert json.loads(fact[6]) == {"class": "boundary_adapter"}
            assert len(fact[7]) == 64 and fact[8] == "present"
            lineage = json.loads(fact[9])["adapter"]["events"]
            actual = reader.execute(
                "SELECT event_id FROM events JOIN event_objects USING(event_id) "
                "WHERE kind IN ('db.begin','db.commit','db.rollback') AND witness_class='boundary_adapter'"
            ).fetchall()
            assert len(actual) == 4 and set(lineage) == {event_id for event_id, in actual}
        vocabulary = json.loads(files("evidattice").joinpath("stage1_vocabulary.json").read_bytes())
        for family, selectors in vocabulary["source_families"].items():
            columns = {entry[1] for entry in reader.execute(f"PRAGMA table_info({family})")}
            assert selectors.keys() - {"value", "censor_lower"} <= columns
    assert inspect.runs(tmp_path / "detached" / path.name)["error"]["code"] == "incompatible_profile"


@pytest.mark.parametrize("options, reason", [({"sampled": True}, "sampled"), ({"max_events": 1}, "lost_inputs")])
def test_partial_adapter_cannot_emit_exact_zero_or_cross_attempts(tmp_path, options, reason):
    from evidattice.adapters import Adapters

    path = tmp_path / "loss.sqlite"
    with BehaviorRecorder(path) as recorder, closing(sqlite3.connect(":memory:")) as connection:
        for attempt in (1, 2):
            with recorder.scenario("work", conditions={"attempt": attempt}) as execution:
                with Adapters(execution, recorder=recorder, **(options if attempt == 1 else {})) as capture:
                    db = capture.sqlite(connection, exclusive=True)
                    if attempt == 2:
                        expired.execute("BEGIN")
                        expired.rollback()
                    db.execute("BEGIN")
                    db.commit()
                    expired = db
    with _portable_read(path, tmp_path / "copy") as reader:
        rows = reader.execute(
            "SELECT c.status, c.reason, c.loss_count, m.status, m.value_int, m.reason "
            "FROM coverage c JOIN measurements m USING(execution_id,source_id) "
            "JOIN metric_definitions d USING(definition_id) JOIN scenario_executions s USING(execution_id) "
            "WHERE d.metric_key='db.rollback' ORDER BY json_extract(s.conditions_json,'$.attempt')"
        ).fetchall()
        assert rows == [("partial", reason, int(reason == "lost_inputs"), "missing", None, reason),
                        ("complete", None, 0, "present", 0, None)]


def test_adapter_writer_rejection_preserves_operation_and_open_inventory(tmp_path):
    path = tmp_path / "overload.sqlite"
    from evidattice.adapters import Adapters

    with BehaviorRecorder(path, max_pending_bytes=1) as recorder, closing(sqlite3.connect(":memory:")) as native:
        with recorder.scenario("limited") as execution:
            with Adapters(execution, recorder=recorder) as adapters:
                db = adapters.sqlite(native, exclusive=True)
                db.execute("BEGIN")
                db.execute("CREATE TABLE example(n)")
                db.commit()
                assert native.execute("SELECT * FROM example").fetchall() == []
            execution.measure("manual", 2, value_type="int")
        assert recorder.loss_counts["queue_bytes"] > 0
    with _portable_read(path, tmp_path / "copy") as reader:
        assert reader.execute("SELECT close_state FROM runs").fetchone() == ("incomplete",)
        assert reader.execute("SELECT status, loss_count>0, reason, completion_event_id FROM coverage").fetchone() == (
            "unknown", 1, "lost_inputs", None,
        )
        assert reader.execute("SELECT origin, value_int FROM measurements").fetchall() == [("declared", 2)]


# The application only knows about an existing HTTP client and its own request IDs.
_DELIVERY = """
def test_existing_delivery(client):
    outcomes = []
    for request_id in ("r1", "r2"):
        client.request("POST", "/deliver", body=b'{"committed":true,"effects":88}',
                       headers={"X-Request-ID": request_id, "Authorization": "Bearer syntheticHTTPcanary"})
        with client.getresponse() as response:
            outcomes.append(response.status)
            assert response.read() == b"accepted"
    assert outcomes == [503, 202]
"""

_PROVIDER = '''
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import sqlite3
import sys
from threading import Thread

import pytest
import evidattice
from evidattice.adapters import Adapters, SinkSnapshot
from evidattice.pytest_scope import current_scenario


@pytest.fixture
def client():
    target = Path(os.environ["PYTEST_SCOPE_FIXTURE_REPORT"]).with_suffix(".provider")
    action = os.environ["DELIVERY_MODE"]
    with closing(sqlite3.connect(target)) as store:
        store.executescript("""
            CREATE TABLE receipts(request TEXT PRIMARY KEY);
            CREATE TABLE deliveries(effect TEXT PRIMARY KEY, request TEXT);
            CREATE TABLE terminal(done INTEGER);
        """)

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            request = self.headers["X-Request-ID"]
            self.rfile.read(int(self.headers["Content-Length"]))
            with closing(sqlite3.connect(target)) as sink:
                if action != "absent" or request != "r2":
                    sink.execute("INSERT INTO receipts VALUES (?)", (request,))
                    sink.commit()
                    identity = request if action == "twice" else "one"
                    sink.execute("INSERT OR IGNORE INTO deliveries VALUES (?, ?)", (identity, request))
                    if action == "rollback":
                        sink.rollback()
                    else:
                        sink.commit()
            self.send_response(503 if request == "r1" else 202)
            self.end_headers()
            self.wfile.write(b"accepted")

        def log_message(self, *args):
            pass

    def snapshot():
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as reader:
            reader.execute("BEGIN")
            receipts = tuple(row[0] for row in reader.execute("SELECT request FROM receipts"))
            effects = tuple(reader.execute("SELECT effect,request FROM deliveries"))
            terminal = reader.execute("SELECT done FROM terminal").fetchall() == [(1,)]
            return SinkSnapshot(subject="delivery", receipts=receipts, effects=effects, terminal=terminal)

    with HTTPServer(("127.0.0.1", 0), Endpoint) as server, Adapters(current_scenario()) as bindings:
        thread = Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            with closing(HTTPConnection(*server.server_address, timeout=5)) as native:
                client = bindings.http(native, exclusive=True, exposed=True)
                bindings.sink(snapshot, subject="delivery", request_header="X-Request-ID")
                yield client
        finally:
            server.shutdown()
            thread.join()
            if action != "unfinished":
                with closing(sqlite3.connect(target)) as store, store:
                    store.execute("INSERT INTO terminal VALUES (1)")
    target.with_suffix(".identity.json").write_text(json.dumps([sys.executable, evidattice.__file__]))
'''


@pytest.mark.parametrize("mode,expected,reason", [
    ("dedup", 1, None), ("twice", 2, None), ("rollback", 0, None),
    ("absent", None, "receipt_missing"), ("unfinished", None, "terminal_missing"),
])
def test_attempts_and_independent_committed_simulation(tmp_path, monkeypatch, mode, expected, reason):
    import sys
    import evidattice
    from tests.test_pytest_scope import _run_pytest, _source_hashes, _suite

    directory = tmp_path / "delivery"
    _suite(directory, {"test_delivery.py": _DELIVERY}, _PROVIDER)
    monkeypatch.setenv("DELIVERY_MODE", mode)
    comparisons = {}
    for name in ("off", "on"):
        before = _source_hashes(directory)
        process, report, path = _run_pytest(directory, name, build="fixture" if name == "on" else None)
        assert process.returncode == 0, process.stdout + process.stderr
        assert _source_hashes(directory) == before
        interpreter, module = json.loads((directory / f"{name}.identity.json").read_text())
        assert os.path.normpath(interpreter) == os.path.normpath(sys.executable) and module == evidattice.__file__
        with closing(sqlite3.connect((directory / f"{name}.provider").as_uri() + "?mode=ro", uri=True)) as db:
            receipts = db.execute("SELECT request FROM receipts ORDER BY request").fetchall()
            effects = db.execute("SELECT effect, request FROM deliveries ORDER BY effect").fetchall()
            terminal = db.execute("SELECT done FROM terminal").fetchall()
            assert receipts == ([("r1",)] if mode == "absent" else [("r1",), ("r2",)])
            assert len(effects) == (2 if mode == "twice" else 0 if mode == "rollback" else 1)
            assert terminal == ([] if mode == "unfinished" else [(1,)])
        comparisons[name] = {"sources": before, "native": report, "receipts": receipts,
                             "effects": effects, "terminal": terminal}
    assert comparisons["off"] == comparisons["on"]
    (directory / "delivery-comparison.json").write_text(json.dumps(comparisons))
    with _portable_read(path, tmp_path / "detached") as db:
        assert _counts(db) == {"http.attempt": 2, "sink.receipt": 2 if expected is not None else None,
                               "sink.effect": expected}
        assert db.execute("SELECT native_outcome FROM operations WHERE kind='http' ORDER BY started_at").fetchall() == [
            ("503",), ("202",),
        ]
        population, = db.execute(
            "SELECT status, reason, expected_inputs_json, available_inputs_json, completion_event_id, "
            "retention_json, predicate_json FROM coverage WHERE source_id='adapter.sink'"
        )
        assert population[:2] == ("complete" if expected is not None else "partial", reason)
        assert (json.loads(population[2]) == json.loads(population[3])) == (expected is not None)
        assert population[4] and json.loads(population[5])["tier"] == "T0"
        assert json.loads(population[6])["scope"] == "simulated"
        assert db.execute("SELECT count(*) FROM events WHERE kind='sink.receipt'").fetchone() == (len(receipts),)
        assert db.execute("SELECT count(*) FROM events WHERE kind='sink.effect'").fetchone() == (len(effects),)
        assert db.execute(
            "SELECT count(*) FROM events a JOIN event_edges e ON a.event_id=e.source_event_id "
            "JOIN events b ON b.event_id=e.target_event_id WHERE a.kind='http.attempt' AND b.kind='sink.receipt'"
        ).fetchone() == (len(receipts),)
    assert b"syntheticHTTPcanary" not in path.read_bytes()
    assert inspect.runs(path)["error"]["code"] == "incompatible_profile"


@pytest.mark.parametrize("tier", ["T0", "T1", "T2"])
def test_adapter_tiers_and_spoofed_application_claim(tmp_path, tier, monkeypatch, caplog, capsys):
    from http.client import HTTPConnection
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    from evidattice.adapters import Adapters, SinkSnapshot

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    path = tmp_path / "tier.sqlite"
    canary = "synthetic-correlation-canary"
    denied = "synthetic-field-canary"
    options = dict(tier=tier, deny_values=(canary, denied), max_field_bytes=80,
                   allow_members={"state.delivery": ["/accepted"], "payload": ["/note", "/bad"]},
                   allow_values={"object.key": ["public"]})

    def observe():
        return SinkSnapshot(subject=canary, receipts=(canary,), effects=(("effect", canary),), terminal=True,
                            state={"accepted": True, "protected": denied},
                            payload={"note": "permitted", "bad": denied, "authorization": canary})

    with BehaviorRecorder(path, **options) as recorder, recorder.scenario("checkout") as execution:
        # Observe the actual objects waiting for writer admission.
        queued = []
        admit = recorder._writer.admit

        def check_admission(scope, size, persist, **kwargs):
            queued.append(repr([cell.cell_contents for cell in persist.__closure__]))
            return admit(scope, size, persist, **kwargs)

        monkeypatch.setattr(recorder._writer, "admit", check_admission)
        with HTTPServer(("127.0.0.1", 0), Handler) as server, Adapters(execution, recorder=recorder) as bindings:
            with closing(HTTPConnection(*server.server_address, timeout=5)) as client:
                http = bindings.http(client, exclusive=True, exposed=True)
                bindings.sink(observe, subject=canary, request_header="X-Request-ID")
                thread = Thread(target=server.handle_request)
                thread.start()
                http.request("GET", "/", headers={"X-Request-ID": canary})
                http.getresponse().read()
                thread.join(timeout=5)
                assert not thread.is_alive()
                execution.business_event("sink.effect", source_id="adapter.sink", source_event_id="claim",
                                         component="adapters", payload={"note": "app-claim", "bad": denied})
        assert queued
        for secret in (canary, denied):
            assert all(secret not in item for item in queued)
            assert all(secret.encode() not in item.read_bytes() for item in tmp_path.glob("tier.sqlite*"))
    with _portable_read(path, tmp_path / "detached") as db:
        assert _counts(db)["sink.effect"] == 1
        assert db.execute("SELECT count(*) FROM correlation_keys").fetchone() == (0,)
        assert sorted(db.execute("SELECT provenance, witness_class FROM events WHERE kind='sink.effect'")) == [
            ("declared", "app_reported"), ("observed", "boundary_adapter"),
        ]
        fields = db.execute(
            "SELECT a.body_text, a.omitted_reason FROM object_states o JOIN artifacts a ON o.state_ref=a.artifact_id "
            "WHERE projection='delivery'"
        ).fetchall()
        assert fields == ([(None, "tier_not_enabled")] if tier == "T0" else [('{"accepted":true}', None)])
        assert (b"permitted" in path.read_bytes()) == (tier == "T2")
    streams = capsys.readouterr()
    for secret in (canary, denied):
        assert secret not in caplog.text + streams.out + streams.err
        assert secret.encode() not in path.read_bytes()


def test_adapter_predicate_and_metric_identity_across_attempts(tmp_path):
    from evidattice.adapters import Adapters, StateQuery

    path = tmp_path / "counts.sqlite"
    ledger = tmp_path / "orders.sqlite"

    def factory():
        reader = sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)
        reader.execute("PRAGMA query_only=ON")
        return reader

    with BehaviorRecorder(path) as recorder, closing(sqlite3.connect(ledger)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE delivery(id TEXT)")
        for limit in (3, 4):
            query = StateQuery(dialect="sqlite", database=str(ledger), table="delivery", column="id",
                               subject="A", approved=(("delivery", "id"),), factory=factory, limit=limit)
            with recorder.scenario("retry") as execution, Adapters(execution, recorder=recorder) as capture:
                app = capture.sqlite(writer, exclusive=True, database=ledger)
                capture.state(query)
                app.execute("INSERT INTO delivery VALUES ('A')")
                app.commit()
    with _portable_read(path, tmp_path / "copy") as db:
        rows = db.execute(
            "SELECT json_extract(c.predicate_json,'$.limit'), m.value_int, d.definition_hash, c.execution_id "
            "FROM coverage c LEFT JOIN measurements m ON m.witness_event_id=c.completion_event_id "
            "LEFT JOIN metric_definitions d USING(definition_id) WHERE c.source_id='adapter.state' ORDER BY 1"
        ).fetchall()
        assert [row[:2] for row in rows] == [(3, 1), (4, 2)]
        assert rows[0][2] == rows[1][2] and rows[0][3] != rows[1][3]


def test_adapter_capture_off_uses_native_http_and_database(tmp_path):
    from http.client import HTTPConnection
    from evidattice.adapters import Adapters

    with closing(HTTPConnection("localhost")) as client, closing(sqlite3.connect(":memory:")) as db:
        with Adapters(None) as off:
            assert off.http(client) is client
            assert off.sqlite(db) is db


def test_adapter_authorization_belongs_to_pytest_function_setup(tmp_path):
    from tests.test_pytest_scope import _run_pytest, _suite

    directory = tmp_path / "setup"
    body = """
    import pytest
    from evidattice.adapters import Adapters
    from evidattice.pytest_scope import current_scenario

    @pytest.fixture(scope="session")
    def shared():
        with pytest.raises(ValueError):
            Adapters(current_scenario())

    @pytest.fixture
    def setup(shared):
        with Adapters(current_scenario()) as bindings:
            yield bindings

    def test_application(setup):
        from queue import Queue
        with pytest.raises(ValueError):
            setup.queue(Queue(), exclusive=True)
        with pytest.raises(ValueError):
            Adapters(current_scenario())
    """
    _suite(directory, {"test_authorization.py": body})
    process, report, path = _run_pytest(directory, "setup", build="fixture")
    assert process.returncode == report["exit"] == 0, process.stdout + process.stderr
    with _portable_read(path, tmp_path / "copy") as db:
        assert db.execute("SELECT count(*) FROM coverage").fetchone() == (0,)


def test_atomic_counts_preserve_a_conflicting_declared_measurement(tmp_path):
    from evidattice.adapters import Adapters

    path = tmp_path / "collision.sqlite"
    with BehaviorRecorder(path) as recorder, closing(sqlite3.connect(":memory:")) as raw:
        with recorder.scenario("declared") as execution:
            execution.measure("db.commit", 34, namespace="adapter", value_type="int")
            with Adapters(execution, recorder=recorder) as bindings:
                connection = bindings.sqlite(raw, exclusive=True)
                connection.execute("BEGIN")
                connection.commit()
    with _portable_read(path, tmp_path / "copy") as db:
        assert db.execute("SELECT origin, value_int FROM measurements").fetchall() == [("declared", 34)]
        assert db.execute("SELECT status,reason FROM coverage").fetchone() == ("partial", "definition_conflict")


_HEADER_CANARY = "syntheticHTTPcanary"


def _send_header_batch(client, alternate):
    statuses = []
    for request, other in (("wire-before", None), ("wire-a", "wire-b"),
                           ("wire-b", "wire-a"), ("wire-after", None)):
        headers = {"Authorization": _HEADER_CANARY}
        if other and alternate:
            headers[alternate] = request
            request = other
        headers["X-Request-ID"] = request
        client.request("POST", "/deliver", headers=headers)
        with client.getresponse() as response:
            statuses.append(response.status)
    return statuses


@pytest.mark.parametrize("mapped", [True, False])
@pytest.mark.parametrize("name_type", ["plain", "bytes", "subclass"])
def test_adapter_designated_header_identity(tmp_path, name_type, mapped):
    from contextlib import ExitStack
    from hashlib import sha256
    from http.client import HTTPConnection
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from inspect import getsource
    from threading import Thread
    from evidattice.adapters import Adapters, SinkSnapshot

    class Header(str):
        pass

    alternate = {"bytes": b"x-request-id", "subclass": Header("x-request-id")}.get(name_type)
    requests = ("wire-before", "wire-a", "wire-b", "wire-after")
    subjects = dict(zip(requests, ("first", "second", "third", "last")))
    mapping = {"subjects": subjects, "request_header": "X-Request-ID"} if mapped else {}
    recording = tmp_path / "headers.sqlite"

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            # The provider takes the first value. A second ordinary string key
            # swaps the middle two IDs while leaving the set of receipts intact.
            names = self.headers.get_all("X-Request-ID")
            request = names[0]
            with closing(sqlite3.connect(store)) as db, db:
                db.execute("INSERT INTO receipts VALUES (?,?)", (request, json.dumps(names)))
                if request in ("wire-a", "wire-after"):
                    db.execute("INSERT INTO deliveries VALUES (?,?)", ("sent-" + request, request))
            self.send_response(200 + requests.index(request))
            self.end_headers()

        def log_message(self, *args):
            pass

    def snapshot():
        with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            return SinkSnapshot(subject="delivery",
                                receipts=tuple(r for r, in db.execute("SELECT request FROM receipts")),
                                effects=tuple(db.execute("SELECT effect,request FROM deliveries")),
                                terminal=db.execute("SELECT done FROM terminal").fetchall() == [(1,)])

    pairs = {}
    for mode in ("off", "on"):
        store = tmp_path / (mode + ".provider")
        with closing(sqlite3.connect(store)) as db:
            db.executescript("CREATE TABLE receipts(request TEXT PRIMARY KEY, wire TEXT);"
                             "CREATE TABLE deliveries(effect TEXT PRIMARY KEY, request TEXT);"
                             "CREATE TABLE terminal(done INTEGER);")
        with ExitStack() as stack:
            recorder = scenario = None
            if mode == "on":
                recorder = stack.enter_context(BehaviorRecorder(recording))
                scenario = stack.enter_context(recorder.scenario("delivery"))
            capture = stack.enter_context(Adapters(scenario, recorder=recorder))
            server = stack.enter_context(HTTPServer(("127.0.0.1", 0), Provider))
            raw = stack.enter_context(closing(HTTPConnection(*server.server_address, timeout=5)))
            client = capture.http(raw, exclusive=True, exposed=True, **mapping)
            capture.sink(snapshot, subject="delivery", request_header="X-Request-ID")
            thread = Thread(target=server.serve_forever, args=(0.01,))
            thread.start()
            try:
                statuses = _send_header_batch(client, alternate)
            finally:
                server.shutdown()
                thread.join()
            with closing(sqlite3.connect(store)) as db, db:
                db.execute("INSERT INTO terminal VALUES (1)")
        with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db:
            wire = [json.loads(v) for v, in db.execute("SELECT wire FROM receipts ORDER BY rowid")]
            effects = db.execute("SELECT request FROM deliveries ORDER BY rowid").fetchall()
            pairs[mode] = {"body_sha256": sha256(getsource(_send_header_batch).encode()).hexdigest(),
                           "statuses": statuses, "wire": wire, "effects": [r for r, in effects],
                           "terminal": db.execute("SELECT done FROM terminal").fetchone()[0]}
    (tmp_path / "headers-native.json").write_text(json.dumps(pairs))
    assert pairs["off"] == pairs["on"]
    expected = [[r] for r in requests]
    if alternate:
        expected[1:3] = [["wire-a", "wire-b"], ["wire-b", "wire-a"]]
    assert wire == expected and statuses == [200, 201, 202, 203]
    assert pairs["on"]["effects"] == ["wire-a", "wire-after"] and pairs["on"]["terminal"] == 1
    stored = recording.read_bytes()
    assert all(value.encode() not in stored for value in (*requests, _HEADER_CANARY))
    with _portable_read(recording, tmp_path / "detached") as db:
        operations = db.execute(
            "SELECT native_outcome, a.object_id, b.object_id FROM operations o "
            "LEFT JOIN event_objects a ON a.event_id=o.start_event_id AND a.qualifier='subject' "
            "LEFT JOIN event_objects b ON b.event_id=o.end_event_id AND b.qualifier='subject' "
            "WHERE o.kind='http' ORDER BY o.started_at"
        ).fetchall()
        assert [status for status, _, _ in operations] == list(map(str, statuses))
        assert all(a == b for _, a, b in operations)
        if mapped:
            first, second, third, last = [a for _, a, _ in operations]
            assert first and last and first != last
            if alternate:
                assert second is None and third is None
            else:
                assert second and third and len({first, second, third, last}) == 4
        edges = db.execute(
            "SELECT o.native_outcome FROM operations o JOIN event_edges r ON r.source_event_id=o.end_event_id "
            "JOIN event_edges e ON e.source_event_id=r.target_event_id WHERE r.qualifier='request' "
            "AND e.qualifier='simulated' ORDER BY o.started_at"
        ).fetchall()
        assert edges == ([] if alternate else [("201",), ("203",)])
        assert db.execute("SELECT count(*) FROM event_edges WHERE qualifier='request'").fetchone() == (
            0 if alternate else 4,
        )
        assert _counts(db) == {"http.attempt": None if mapped and alternate else 4,
                               "sink.receipt": None if alternate else 4, "sink.effect": None if alternate else 2}
        reasons = dict(db.execute("SELECT source_id,reason FROM coverage"))
        assert reasons["adapter.http"] == ("subject_unresolved" if mapped and alternate else None)
        assert reasons["adapter.sink"] == ("correlation_unresolved" if alternate else None)
