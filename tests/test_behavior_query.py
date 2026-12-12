"""Independent committed-state snapshots through the SQLite and PostgreSQL boundaries."""

from contextlib import closing, contextmanager
from dataclasses import replace
from hashlib import sha256
from inspect import getsource
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

import pytest

from evidattice.adapters import Adapters, StateQuery
from evidattice.behavior import BehaviorRecorder
from tests.test_pytest_scope import _portable_read, _run_pytest, _source_hashes, _suite


def _query(factory, database, *, dialect="sqlite", subject="widget", limit=20):
    return StateQuery(factory=factory, dialect=dialect, database=str(database),
                      approved=(("ledger", "item"),), table="ledger", column="item",
                      subject=subject, limit=limit)


def _rows(reader):
    measurement, = reader.execute(
        "SELECT status, value_int, reason, origin FROM measurements JOIN metric_definitions USING(definition_id) "
        "WHERE namespace='adapter' AND metric_key='state.rows'"
    )
    coverage, = reader.execute("SELECT status, reason FROM coverage WHERE source_id='adapter.state'")
    assert measurement[3] == "observed"
    assert coverage == ("complete" if measurement[0] == "present" else "partial", measurement[2])
    return measurement[:3]


def _capture(tmp_path, native, query, act, *, app_target=None):
    path = tmp_path / "behavior.sqlite"
    with BehaviorRecorder(path) as recorder, recorder.scenario("inventory") as scenario:
        with Adapters(scenario, recorder=recorder) as adapters:
            connection = getattr(adapters, query.dialect)(
                native, exclusive=True, database=app_target or query.database,
            )
            adapters.state(query)
            act(connection)
    with _portable_read(path, tmp_path / "detached") as reader:
        assert reader.execute("SELECT count(*) FROM events WHERE family='db'").fetchone()[0] > 0
        return _rows(reader)


class _ComplianceConnection:
    """Only the fresh reader API. Record every effect, including attempts to write or commit."""

    def __init__(self, dialect, target):
        self.calls = []
        self.samples = [(1,), (1,)]
        self.closed = False
        self.in_transaction = self.autocommit = False
        self.info = SimpleNamespace(transaction_status=0, dbname=target, host="local", port=5432)
        self.mode = ((str(target), 1, 0, "wal") if dialect == "sqlite"
                     else (target, "on", "repeatable read", True, False))

    def cursor(self):
        return self

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        self.rows = iter(self.samples if sql.startswith("SELECT 1 FROM") else [self.mode])
        return self

    def fetchone(self):
        return next(self.rows, None)

    def close(self):
        self.closed = True


@pytest.mark.parametrize("dialect, schema, marker", [("sqlite", "main", "?"), ("postgresql", "public", "%s")])
def test_behavior_query_uses_only_bounded_bound_selects(tmp_path, dialect, schema, marker):
    target = tmp_path / "file.db" if dialect == "sqlite" else "postgres"
    if dialect == "sqlite":
        target.touch()
    reader = _ComplianceConnection(dialect, target)
    native = _ComplianceConnection(dialect, target)
    value = "quote' OR 1=1 --"
    query = _query(lambda: reader, target, dialect=dialect, subject=value)
    result = query.read(application=native)
    assert (result.count, result.reason) == (2, None)
    assert reader.closed and not native.closed and not native.calls
    assert len(reader.calls) == 2 and all(sql.startswith("SELECT ") for sql, _ in reader.calls)
    assert reader.calls[-1] == (
        f'SELECT 1 FROM "{schema}"."ledger" AS target WHERE target."item" = {marker} LIMIT {marker}', (value, 21),
    )
    assert value not in repr(query)
    for overrides in ({"table": "other"}, {"column": "other"}, {"dialect": "other"}, {"table": "ledger;DROP"},
                      {"column": 'a"b'}, {"column": "a.b"}, {"limit": True}, {"limit": 10001},
                      {"table": "a;drop", "approved": (("a;drop", "item"),)}):
        with pytest.raises(ValueError):
            replace(query, **overrides)
    for subject in (None, "", " ", True, 1.0, ["x"], {"x": 3}, "n\x00x", 2**65, "a" * 512):
        result = replace(query, subject=subject).read(application=native)
        assert result.count is None and result.reason == "subject_unresolved"
    assert len(reader.calls) == 2
    assert replace(query, factory=lambda: native).read(application=native).count is None
    assert not native.closed and not native.calls
    (tmp_path / "query-binding.json").write_text(json.dumps(reader.calls))
    wrong = _ComplianceConnection(dialect, target)
    wrong.samples = [(True,)]
    refused = replace(query, factory=lambda: wrong).read(application=native)
    assert refused.count is None and refused.reason == "state_read_failed"
    assert wrong.closed and not native.closed and not native.calls


def _application(path):
    app = sqlite3.connect(path)
    app.execute("PRAGMA journal_mode=WAL")
    app.execute("CREATE TABLE ledger(item TEXT)")
    return app


def _readonly(path):
    reader = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)
    reader.execute("PRAGMA query_only=ON")
    return reader


def _insert(connection):
    connection.execute("INSERT INTO ledger VALUES ('widget')")
    connection.commit()


@pytest.mark.parametrize("mode,reason", [
    ("private", "unsupported_db_mode"),
    ("rollback", "commit_boundary_unverified"),
    ("wrapped", "commit_boundary_unverified"),
    ("savepoint", "commit_boundary_unverified"),
    ("dirty", "unsupported_db_mode"),
    ("locked", "state_read_failed"),
    ("denied", "state_read_failed"),
    ("renamed", "state_read_failed"),
    ("truncated", "state_read_truncated"),
    ("subject", "subject_unresolved"),
    ("empty", None),
])
def test_behavior_sqlite_committed_and_unknown_state(tmp_path, mode, reason):
    path = tmp_path / "ledger.sqlite"
    database = ":memory:" if mode == "private" else path
    calls = []

    def factory():
        calls.append("reader")
        reader = _readonly(path)
        if mode == "dirty":
            reader.execute("PRAGMA read_uncommitted=ON")
        if mode == "denied":
            reader.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ
                                  else sqlite3.SQLITE_OK)
        return reader

    def act(connection):
        if mode == "savepoint":
            connection.execute("SAVEPOINT standalone")
        connection.execute("INSERT INTO ledger VALUES ('other')")
        if mode == "rollback":
            connection.rollback()
        elif mode == "savepoint":
            connection.execute("RELEASE standalone")
        elif mode != "wrapped":
            if mode == "truncated":
                connection.execute("INSERT INTO ledger VALUES ('widget'), ('widget')")
            connection.commit()

    with closing(_application(database)) as app:
        if mode == "locked":
            app.execute("PRAGMA locking_mode=EXCLUSIVE")
        if mode == "wrapped":
            app.execute("BEGIN")
        query = _query(factory, database, subject=None if mode == "subject" else "widget", limit=1)
        if mode == "renamed":
            query = replace(query, column="old_name", approved=(("ledger", "old_name"),))
        result = _capture(tmp_path, app, query, act)
        assert app.in_transaction == (mode == "wrapped")
        if app.in_transaction:
            app.rollback()
        assert app.execute("SELECT count(*) FROM ledger").fetchone() == (
            0 if mode in ("rollback", "wrapped") else 3 if mode == "truncated" else 1,
        )
    if reason:
        assert result == ("missing", None, reason)
    else:
        assert result == ("present", 0, None)
    assert len(calls) == int(mode in ("locked", "denied", "renamed", "dirty", "truncated", "empty"))


def test_behavior_wal_reader_is_separate_readonly_and_snapshot_consistent(tmp_path):
    path = tmp_path / "ledger.sqlite"
    with closing(_application(path)) as writer:
        _insert(writer)
        with closing(_readonly(path)) as reader:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                reader.execute("DELETE FROM ledger")
        query = _query(lambda: _readonly(path), path)
        _check_snapshot(query, writer)
        writable = replace(query, factory=lambda: sqlite3.connect(path))
        assert writable.read(application=writer).reason == "unsupported_db_mode"
        assert replace(query, factory=lambda: writer).read(application=writer).count is None
        with closing(_application(tmp_path / "different.sqlite")):
            wrong_target = replace(query, factory=lambda: _readonly(tmp_path / "different.sqlite"))
            assert wrong_target.read(application=writer).reason == "unsupported_db_mode"
        assert writer.execute("SELECT count(*) FROM ledger").fetchone() == (2,)


def test_behavior_state_refuses_mismatched_application_database(tmp_path):
    expected, different = tmp_path / "expected.sqlite", tmp_path / "different.sqlite"
    with closing(_application(expected)) as application, closing(_application(different)):
        query = _query(lambda: _readonly(different), different)
        result = _capture(tmp_path, application, query, _insert, app_target=str(expected))
        assert result == ("missing", None, "unsupported_db_mode")
        assert application.execute("SELECT item FROM ledger").fetchall() == [("widget",)]


@pytest.mark.parametrize("swap", [False, True])
def test_behavior_wal_target_survives_reader_open(tmp_path, swap):
    path = tmp_path / "on.sqlite"
    original = tmp_path / "committed.sqlite"
    empty = tmp_path / "empty.sqlite"
    with closing(_application(empty)):
        pass

    def factory():
        if swap:
            path.rename(original)
            empty.rename(path)
        return _readonly(path)

    def write_and_close(connection):
        connection.execute("INSERT INTO ledger VALUES ('widget')")
        connection.commit()
        connection.close()

    reports = {}
    for mode in ("off", "on"):
        source = tmp_path / f"{mode}.sqlite"
        with closing(_application(source)) as app:
            body = sha256(getsource(write_and_close).encode()).hexdigest()
            if mode == "on":
                result = _capture(tmp_path, app, _query(factory, path), write_and_close)
            else:
                write_and_close(app)
        # Reopen both stores as the test owner after the recorder has closed.
        with closing(sqlite3.connect(original if mode == "on" and swap else source)) as check:
            reports[mode] = {"body_sha256": body, "rows": check.execute("SELECT item FROM ledger").fetchall()}
    (tmp_path / "wal-comparison.json").write_text(json.dumps(reports))
    assert reports["off"] == reports["on"] and reports["on"]["rows"] == [("widget",)]
    with closing(sqlite3.connect(path)) as current:
        assert current.execute("SELECT count(*) FROM ledger").fetchone() == (0 if swap else 1,)
    recording = tmp_path / "detached" / "behavior.sqlite"
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        assert reader.execute("SELECT count(*) FROM events WHERE kind='db.commit'").fetchone() == (1,)
    assert result == (("missing", None, "unsupported_db_mode") if swap else ("present", 1, None))


def test_behavior_wal_rejects_swapped_back_reader(tmp_path):
    path = tmp_path / "on.sqlite"
    original = tmp_path / "committed.sqlite"
    empty = tmp_path / "empty.sqlite"
    with closing(_application(empty)):
        pass
    opened = []

    def factory():
        path.rename(original)
        empty.rename(path)
        reader = _readonly(path)
        # The handle still points at the replacement after restoring the name.
        opened.append(reader.execute("SELECT count(*) FROM ledger").fetchone())
        path.rename(empty)
        original.rename(path)
        return reader

    def write(connection):
        _insert(connection)
        connection.close()

    with closing(_application(path)) as writer:
        result = _capture(tmp_path, writer, _query(factory, path), write)
    with closing(sqlite3.connect(path)) as owner:
        assert owner.execute("SELECT item FROM ledger").fetchall() == [("widget",)]
    assert opened == [(0,)]
    assert result == ("missing", None, "unsupported_db_mode")


@pytest.mark.parametrize("case", ["matching", "empty", "replaced", "ancestor"])
def test_behavior_wal_reader_directory_continuity(tmp_path, case):
    # A factory can still hold the empty database after the original name,
    # inode and file timestamp have all been restored.
    directory = tmp_path / "on"
    source = directory / "data" / "ledger.sqlite"
    source.parent.mkdir(parents=True)
    replacement = tmp_path / "replacement"
    alternate = replacement / "data" / "ledger.sqlite"
    alternate.parent.mkdir(parents=True)
    with closing(_application(alternate)):
        pass
    observed = {}
    swapped = case in ("replaced", "ancestor")

    def reader():
        before = source.stat()
        active = directory if case == "ancestor" else source.parent
        spare = replacement if case == "ancestor" else alternate.parent
        parked = tmp_path / "parked"
        if swapped:
            active.rename(parked)
            spare.rename(active)
        try:
            db = _readonly(source)
            # Pin the reader's view, allowing SQLite to open its WAL sidecars
            # in both the positive controls and the replacement cases.
            observed["reader_rows"] = db.execute("SELECT item FROM ledger").fetchall()
        finally:
            if swapped:
                active.rename(spare)
                parked.rename(active)
        after = source.stat()
        observed["same_target"] = os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns
        return db

    def commit_and_close(connection):
        _insert(connection)
        connection.close()

    reports = {}
    for mode in ("off", "on"):
        path = source if mode == "on" else tmp_path / "off.sqlite"
        with closing(_application(path)) as app:
            body = sha256(getsource(commit_and_close).encode()).hexdigest()
            if mode == "off":
                commit_and_close(app)
            else:
                query = _query(reader, source, subject="other" if case == "empty" else "widget")
                result = _capture(tmp_path, app, query, commit_and_close)
        with closing(sqlite3.connect(path)) as owner:
            reports[mode] = {"body_sha256": body, "rows": owner.execute("SELECT item FROM ledger").fetchall()}
    (tmp_path / "directory-native.json").write_text(json.dumps(reports))
    (tmp_path / "directory-reader.json").write_text(json.dumps({"case": case, **observed, "recorded": result}))
    assert reports["off"] == reports["on"] and reports["on"]["rows"] == [("widget",)]
    assert observed["same_target"] and observed["reader_rows"] == ([] if swapped else [("widget",)])
    recording = tmp_path / "detached" / "behavior.sqlite"
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("SELECT count(*) FROM events WHERE kind='db.commit'").fetchone() == (1,)
    if swapped:
        assert result == ("missing", None, "unsupported_db_mode")
    else:
        assert result == ("present", int(case == "matching"), None)


@pytest.mark.parametrize("item,alternate", [("widget", "other"), ("other", "widget")])
@pytest.mark.parametrize("swap", [False, True], ids=["stable", "restored"])
def test_behavior_wal_second_observer(tmp_path, item, alternate, swap):
    source = tmp_path / "original" / "ledger.sqlite"
    spare = tmp_path / "alternate" / "ledger.sqlite"
    parked = tmp_path / "parked"
    source.parent.mkdir()
    spare.parent.mkdir()
    with closing(_application(spare)) as replacement:
        replacement.execute("INSERT INTO ledger VALUES (?)", (alternate,))
        replacement.commit()

    observed = {}

    def factory():
        if swap:
            source.parent.rename(parked)
            spare.parent.rename(source.parent)
        try:
            reader = _readonly(source)
            observed["reader_rows"] = reader.execute("SELECT item FROM ledger").fetchall()
        finally:
            if swap:
                source.parent.rename(spare.parent)
                parked.rename(source.parent)
        # A second read at the restored path can create both sidecars while
        # the first connection still holds the replacement.
        with closing(_readonly(source)) as observer:
            observed["observer_rows"] = observer.execute("SELECT item FROM ledger").fetchall()
        observed["sidecars"] = [suffix for suffix in ("-wal", "-shm") if Path(str(source) + suffix).is_file()]
        return reader

    def write(connection):
        connection.execute("INSERT INTO ledger VALUES (?)", (item,))
        connection.commit()
        connection.close()

    reports = {}
    for mode in ("off", "on"):
        path = source if mode == "on" else tmp_path / "off.sqlite"
        with closing(_application(path)) as app:
            body = sha256(getsource(write).encode()).hexdigest()
            if mode == "on":
                result = _capture(tmp_path, app, _query(factory, source), write)
            else:
                write(app)
        with closing(_readonly(path)) as owner:
            reports[mode] = {"body_sha256": body, "rows": owner.execute("SELECT item FROM ledger").fetchall()}

    recording = tmp_path / "detached" / "behavior.sqlite"
    with closing(sqlite3.connect(recording.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        commits, = db.execute("SELECT count(*) FROM events WHERE kind='db.commit'").fetchone()
        snapshots = [json.loads(details)["adapter"]["rows"] for (details,) in db.execute(
            "SELECT details_json FROM events WHERE kind='state.snapshot'"
        )]
    (tmp_path / "observer-native.json").write_text(json.dumps(reports))
    (tmp_path / "observer-reader.json").write_text(json.dumps({
        "swap": swap, **observed, "commits": commits, "snapshots": snapshots, "recorded": result,
    }))
    assert reports["off"] == reports["on"] and reports["on"]["rows"] == [(item,)]
    assert observed["reader_rows"] == [(alternate if swap else item,)]
    assert observed["observer_rows"] == [(item,)] and observed["sidecars"] == ["-wal", "-shm"]
    assert commits == 1
    matches = int(item == "widget")
    assert result == (("missing", None, "unsupported_db_mode") if swap else ("present", matches, None))
    assert snapshots == ([] if swap else [matches])


def _check_snapshot(query, writer):
    # Commit through a different connection after the reader establishes its snapshot.
    class RacingCursor:
        def __init__(self, cursor):
            self.cursor = cursor

        def execute(self, sql, params=()):
            self.cursor.execute(sql, params)
            if sql.startswith("SELECT 1 FROM"):
                _insert(writer)

        def fetchone(self):
            return self.cursor.fetchone()

        def close(self):
            self.cursor.close()

    def race():
        reader = query.factory()
        return SimpleNamespace(info=getattr(reader, "info", None), autocommit=getattr(reader, "autocommit", False),
                               in_transaction=False, cursor=lambda: RacingCursor(reader.cursor()), close=reader.close)

    assert replace(query, factory=race).read(application=writer).count == 1
    assert query.read(application=writer).count == 2


@contextmanager
def _postgres(setup_report=None):
    """Create the live local service only in the explicit PG_BIN selection."""
    import psycopg

    binaries = Path(os.environ["PG_BIN"])
    with TemporaryDirectory(prefix="evpg-", dir="/tmp") as root:
        data = Path(root) / "data"
        started = time.monotonic()

        def run(tool, *arguments):
            subprocess.run([binaries / tool, "-D", data, *arguments], check=True, timeout=45,
                           stdout=subprocess.DEVNULL)

        run("initdb", "--no-locale", "--encoding=UTF8", "--auth-host=reject", "--auth-local=trust", "-U", "fixture")
        run("pg_ctl", "-l", Path(root) / "server.log", "-o",
            f"-k {root} -c listen_addresses='' -c unix_socket_permissions=0700", "-w", "start")
        try:
            with psycopg.connect(host=root, user="fixture", dbname="postgres", autocommit=True) as owner:
                owner.execute("CREATE TABLE ledger(item text)")
                owner.execute("CREATE ROLE actor LOGIN")
                owner.execute("CREATE ROLE observer LOGIN")
                owner.execute("GRANT SELECT,INSERT ON ledger TO actor")
                owner.execute("GRANT SELECT ON ledger TO observer")
                owner.execute("ALTER ROLE observer SET default_transaction_read_only=on")
                owner.execute("ALTER ROLE observer SET default_transaction_isolation='repeatable read'")
                owner.execute("ALTER ROLE observer SET statement_timeout='500ms'")
                assert owner.execute("SHOW listen_addresses").fetchone() == ("",)
                elapsed = time.monotonic() - started
                if setup_report is not None:
                    setup_report.write_text(json.dumps({"setup_seconds": elapsed, "driver": psycopg.__version__,
                                                        "version": owner.execute("SHOW server_version").fetchone()[0]}))
                yield root, owner, elapsed
        finally:
            run("pg_ctl", "-m", "fast", "-w", "stop")


_BODY = """
def test_existing_ledger(database):
    cursor = database.execute("INSERT INTO ledger VALUES ('widget'), ('other')")
    assert cursor.rowcount == 2
    database.commit()
"""

_FIXTURE = """
from contextlib import closing
import sqlite3
import sys
import pytest
from evidattice.adapters import Adapters, StateQuery
from evidattice.pytest_scope import current_scenario
import evidattice


@pytest.fixture
def database():
    dialect = os.environ["TEST_LEDGER_DIALECT"]
    if dialect == "postgresql":
        import psycopg
        database = "postgres"
        def connect(role):
            return psycopg.connect(user=role, dbname=database, host=os.environ["TEST_LEDGER_SOCKET"])
        device = connect("actor")
        def reader():
            return connect("observer")
    else:
        path = Path(os.environ["TEST_LEDGER_DATABASE"])
        database = str(path)
        device = sqlite3.connect(database)
        def reader():
            connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            connection.execute("PRAGMA query_only=ON")
            return connection
    attempts = []
    def factory():
        attempts.append("opened")
        return reader()
    query = StateQuery(dialect=dialect, database=database, table="ledger", column="item",
                       approved=(("ledger", "item"),), subject="widget", factory=factory)
    with closing(device), Adapters(current_scenario()) as bindings:
        app = getattr(bindings, dialect)(device, exclusive=True, database=database)
        bindings.state(query)
        yield app
    report = Path(os.environ["PYTEST_SCOPE_FIXTURE_REPORT"])
    report.with_suffix(".query.json").write_text(json.dumps({
        "factory_calls": attempts, "interpreter": sys.executable, "package": evidattice.__file__,
    }))
"""


def _same_body(tmp_path, monkeypatch, owner, dialect):
    import evidattice

    monkeypatch.setenv("TEST_LEDGER_DIALECT", dialect)
    directory = tmp_path / "ordinary"
    _suite(directory, {"test_ledger.py": _BODY}, _FIXTURE)
    reports = {}
    for mode in ("off", "on"):
        owner.execute("DELETE FROM ledger")
        owner.commit()
        before = _source_hashes(directory)
        process, report, path = _run_pytest(directory, mode, build="fixture" if mode == "on" else None)
        assert process.returncode == 0, process.stdout + process.stderr
        assert before == _source_hashes(directory)
        calls = json.loads((directory / f"{mode}.query.json").read_text())
        assert os.path.normpath(calls["interpreter"]) == os.path.normpath(sys.executable)
        assert calls["package"] == evidattice.__file__
        assert calls["factory_calls"] == (["opened"] if mode == "on" else [])
        rows = owner.execute("SELECT item FROM ledger ORDER BY item").fetchall()
        assert rows == [("other",), ("widget",)]
        reports[mode] = {"sources": before, "native": report, "rows": rows}
    assert reports["off"] == reports["on"]
    with _portable_read(path, tmp_path / "detached") as reader:
        assert _rows(reader) == ("present", 1, None)
        assert reader.execute(
            "SELECT kind FROM events WHERE kind IN ('db.begin','db.commit') ORDER BY monotonic_ns"
        ).fetchall() == [("db.begin",), ("db.commit",)]
    (directory / "query-comparison.json").write_text(json.dumps(reports))


def test_behavior_sqlite_native_ledger(tmp_path, monkeypatch):
    path = tmp_path / "ledger.sqlite"
    with closing(_application(path)) as owner:
        monkeypatch.setenv("TEST_LEDGER_DATABASE", str(path))
        _same_body(tmp_path, monkeypatch, owner, "sqlite")


if "PG_BIN" in os.environ:
    def test_behavior_postgresql_application_read_only(tmp_path):
        import psycopg

        def transact(connection):
            connection.read_only = True
            setting, = connection.execute("SELECT current_setting('transaction_read_only')").fetchone()
            try:
                connection.execute("INSERT INTO ledger VALUES ('blocked')")
            except psycopg.errors.ReadOnlySqlTransaction as exc:
                error = exc.sqlstate
                connection.rollback()
            else:
                error = None
                connection.commit()
            connection.read_only = False
            connection.execute("INSERT INTO ledger VALUES ('widget')")
            connection.commit()
            return setting, error

        reports = {}
        with _postgres(tmp_path / "pg-setup.json") as (socket, owner, _):
            def reader():
                return psycopg.connect(host=socket, dbname="postgres", user="observer")

            query = _query(reader, "postgres", dialect="postgresql")
            for mode in ("off", "on"):
                owner.execute("DELETE FROM ledger")
                with closing(psycopg.connect(host=socket, dbname="postgres", user="actor")) as app:
                    outcomes = []
                    body = sha256(getsource(transact).encode()).hexdigest()
                    if mode == "on":
                        result = _capture(tmp_path, app, query, lambda db: outcomes.append(transact(db)))
                    else:
                        outcomes.append(transact(app))
                    assert app.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
                rows = owner.execute("SELECT item FROM ledger ORDER BY item").fetchall()
                reports[mode] = {"body_sha256": body, "native": outcomes, "rows": rows}
        (tmp_path / "pg-settings-comparison.json").write_text(json.dumps(reports))
        assert reports["off"] == reports["on"]
        assert reports["on"]["native"] == [("on", "25006")] and reports["on"]["rows"] == [("widget",)]
        assert result == ("present", 1, None)

    def test_behavior_postgresql_population_visibility(tmp_path):
        import psycopg

        reports = {}
        with _postgres(tmp_path / "pg-setup.json") as (socket, owner, _):
            def reader():
                return psycopg.connect(host=socket, dbname="postgres", user="observer")

            for mode in ("empty", "matching", "filtered"):
                folder = tmp_path / mode
                folder.mkdir()
                owner.execute("DELETE FROM ledger")
                if mode == "filtered":
                    owner.execute("ALTER TABLE ledger ENABLE ROW LEVEL SECURITY")
                    owner.execute("CREATE POLICY actor_all ON ledger TO actor USING (true)")
                    owner.execute("CREATE POLICY visible ON ledger FOR SELECT TO observer USING (item <> 'widget')")
                subject = "absent" if mode == "empty" else "widget"
                query = _query(reader, "postgres", dialect="postgresql", subject=subject)
                with closing(psycopg.connect(host=socket, dbname="postgres", user="actor")) as app:
                    result = _capture(folder, app, query, _insert)
                sql = "SELECT count(*) FROM ledger WHERE item = %s"
                with closing(reader()) as observer:
                    visible, = observer.execute(sql, (subject,)).fetchone()
                committed, = owner.execute(sql, (subject,)).fetchone()
                reports[mode] = {"owner": committed, "observer": visible, "recorded": result}
        (tmp_path / "pg-visibility.json").write_text(json.dumps(reports))
        assert reports == {
            "empty": {"owner": 0, "observer": 0, "recorded": ("present", 0, None)},
            "matching": {"owner": 1, "observer": 1, "recorded": ("present", 1, None)},
            "filtered": {"owner": 1, "observer": 0, "recorded": ("missing", None, "unsupported_db_mode")},
        }

    def test_behavior_postgresql_native_ledger_and_isolation(tmp_path, monkeypatch):
        import psycopg

        with _postgres() as (socket, owner, elapsed):
            monkeypatch.setenv("TEST_LEDGER_SOCKET", socket)
            _same_body(tmp_path, monkeypatch, owner, "postgresql")

            def connect(role="observer"):
                return psycopg.connect(host=socket, dbname="postgres", user=role)

            query = _query(connect, "postgres", dialect="postgresql")
            with closing(connect()) as reader:
                mode = reader.execute(
                    "SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')"
                ).fetchone()
                assert mode == ("repeatable read", "on")
                with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                    reader.execute("DELETE FROM ledger")
                reader.rollback()
                reader.read_only = False
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    reader.execute("DELETE FROM ledger")
            with closing(connect("actor")) as app:
                _check_snapshot(query, app)
                rollback = tmp_path / "rollback"
                rollback.mkdir()

                def abort(connection):
                    connection.execute("INSERT INTO ledger VALUES ('widget')")
                    connection.rollback()

                assert _capture(rollback, app, query, abort) == ("missing", None, "commit_boundary_unverified")
                assert owner.execute("SELECT count(*) FROM ledger WHERE item='widget'").fetchone() == (2,)

                failed = tmp_path / "failed"
                failed.mkdir()

                def commit_aborted(connection):
                    connection.execute("INSERT INTO ledger VALUES ('widget')")
                    with pytest.raises(psycopg.errors.DivisionByZero):
                        connection.execute("SELECT 1/0")
                    connection.commit()

                assert _capture(failed, app, query, commit_aborted) == ("missing", None, "commit_boundary_unverified")
                assert owner.execute("SELECT count(*) FROM ledger WHERE item='widget'").fetchone() == (2,)

                def unsupported():
                    reader = connect()
                    reader.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
                    return reader

                def stale():
                    reader = connect()
                    reader.execute("SELECT 1")
                    return reader

                def privileged():
                    reader = connect("actor")
                    reader.read_only = True
                    reader.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                    return reader

                assert replace(query, factory=privileged).read(application=app).reason == "unsupported_db_mode"
                assert replace(query, factory=stale).read(application=app).reason == "unsupported_db_mode"
                isolated = tmp_path / "unsupported"
                isolated.mkdir()
                assert _capture(isolated, app, replace(query, factory=unsupported), _insert) == (
                    "missing", None, "unsupported_db_mode",
                )
                assert replace(query, factory=lambda: app).read(application=app).count is None
                assert not app.closed and app.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
                owner.execute("REVOKE SELECT ON ledger FROM observer")
                denied = tmp_path / "denied"
                denied.mkdir()
                assert _capture(denied, app, query, _insert) == ("missing", None, "state_read_failed")
                owner.execute("GRANT SELECT ON ledger TO observer")
                assert query.read(application=app).count == 4
            evidence = {
                "version": owner.execute("SHOW server_version").fetchone()[0], "driver": psycopg.__version__,
                "setup_seconds": elapsed, "transaction": mode,
                "denied": [psycopg.errors.ReadOnlySqlTransaction.sqlstate,
                           psycopg.errors.InsufficientPrivilege.sqlstate],
                "rows": owner.execute("SELECT item FROM ledger ORDER BY item").fetchall(),
            }
        (tmp_path / "postgres-query.json").write_text(json.dumps(evidence))


@pytest.mark.parametrize("completion", ["unbound", "pending", "drained"])
def test_behavior_state_read_needs_worker_completion(tmp_path, completion):
    from queue import Queue

    path = tmp_path / "ledger.sqlite"
    opened = []

    def reader():
        opened.append("reader")
        return _readonly(path)

    recording = tmp_path / "worker.sqlite"
    with closing(_application(path)) as native, BehaviorRecorder(recording) as recorder:
        with recorder.scenario("enqueue") as scenario, Adapters(scenario, recorder=recorder) as capture:
            app = capture.sqlite(native, exclusive=True, database=str(path))
            if completion != "unbound":
                queue = capture.queue(Queue(), exclusive=True)
            capture.state(_query(reader, path), require_worker=True)
            _insert(app)
            if completion != "unbound":
                queue.put("widget")
                queue.worker(lambda _: _insert(app))()
                if completion == "drained":
                    queue.join()
    with _portable_read(recording, tmp_path / "detached") as result:
        if completion == "drained":
            assert _rows(result) == ("present", 2, None)
            assert opened == ["reader"]
        else:
            assert _rows(result) == ("missing", None, "worker_incomplete")
            assert not opened
