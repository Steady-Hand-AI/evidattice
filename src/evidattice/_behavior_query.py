"""Committed state through a bounded, independent DB-API reader."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import sqlite3
from time import monotonic

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,62}")


def _same_file(path, before):
    # A rename away and back can restore the inode while the reader still
    # holds the replacement. Refuse a changed file even if its name returned.
    current = os.stat(path)
    return os.path.samestat(before, current) and before.st_ctime_ns == current.st_ctime_ns


def _directory_state(database):
    path = Path(database)
    resolved = path.resolve(strict=True)
    # A directory swap can leave the main file's inode and ctime intact.
    # Include ancestors on both sides of any symlink, without listing them.
    parents = {p: p.lstat() for p in set(path.parents).union(resolved.parents)}
    sidecars = (Path(str(resolved) + suffix) for suffix in ("-wal", "-shm"))
    return parents, resolved.parent, tuple(p for p in sidecars if not p.exists())


def _same_directories(state):
    parents, containing, absent = state
    changed = set()
    for path, before in parents.items():
        current = path.lstat()
        if not os.path.samestat(before, current):
            return False
        if before.st_ctime_ns == current.st_ctime_ns:
            continue
        # Renaming a directory changes its ctime without updating its
        # contents. Ordinary child creation updates mtime and ctime together.
        if before.st_mtime_ns == current.st_mtime_ns or current.st_mtime_ns != current.st_ctime_ns:
            return False
        # Even a read-only connection can create WAL sidecars on first use.
        if path == containing and not any(p.is_file() for p in absent):
            return False
        changed.add(path)
    # A rename also changes the entry in the parent. A second reader can
    # create sidecars after restoration, masking the moved directory's own
    # timestamp pattern. Never excuse changes at both levels together.
    return all(path.parent not in changed for path in changed)


@dataclass(frozen=True, slots=True)
class QueryResult:
    count: int | None
    reason: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class StateQuery:
    """One setup-approved equality predicate on main (SQLite) or public (PostgreSQL).

    The factory supplies a fresh, unshared, read-only connection to the named
    database. Use an absolute path for SQLite. Only the count leaves the reader.
    The fixture owns both the subject binding and the table/column allowlist.
    """

    dialect: str
    factory: Callable = field(repr=False)
    database: str = field(repr=False)
    approved: tuple[tuple[str, str], ...] = field(repr=False)
    table: str = field(repr=False)
    column: str = field(repr=False)
    subject: str | int | None = field(repr=False)
    limit: int = 1000

    def __post_init__(self):
        if type(self.dialect) is not str or self.dialect not in ("sqlite", "postgresql"):
            raise ValueError("unsupported state query dialect")
        if type(self.approved) is not tuple or not 1 <= len(self.approved) <= 64:
            raise ValueError("provide approved table and column pairs")
        for pair in (*self.approved, (self.table, self.column)):
            if (type(pair) is not tuple or len(pair) != 2
                    or any(type(name) is not str or not _IDENTIFIER.fullmatch(name) for name in pair)):
                raise ValueError("invalid state query identifier")
        if (self.table, self.column) not in self.approved:
            raise ValueError("unapproved state query predicate")
        if not callable(self.factory) or type(self.limit) is not int or not 1 <= self.limit <= 10000:
            raise ValueError("state query requires a reader factory and a bounded row limit")

    def mode_reason(self, *, application):
        if (type(self.database) is not str or not self.database
                or (self.dialect == "sqlite" and not os.path.isabs(self.database))
                or (self.dialect == "postgresql" and application.info.dbname != self.database)):
            return "unsupported_db_mode"
        if type(self.subject) is int and -(2**63) <= self.subject < 2**63:
            return None
        if (type(self.subject) is str and 0 < len(self.subject) <= 256 and self.subject.strip()
                and "\x00" not in self.subject and self.subject.isprintable()):
            return None
        return "subject_unresolved"

    def _verified(self, reader, cursor, application, target):
        if self.dialect == "sqlite":
            if reader.in_transaction:
                return False
            if isinstance(reader, sqlite3.Connection):
                deadline = monotonic() + 1
                reader.set_progress_handler(lambda: monotonic() > deadline, 1000)
            cursor.execute(
                "SELECT file, query_only, read_uncommitted, journal_mode FROM pragma_database_list, "
                "pragma_query_only, pragma_read_uncommitted, pragma_journal_mode WHERE name='main'"
            )
            filename, query_only, dirty, journal = cursor.fetchone()
            return (query_only == 1 and dirty == 0 and journal == "wal" and bool(filename)
                    and os.path.samefile(filename, self.database) and _same_file(filename, target))

        # In psycopg, a non-autocommit SELECT starts the transaction. A reader
        # already in a transaction could have a snapshot older than the commit.
        info, app = reader.info, application.info
        if (reader.autocommit or info.transaction_status != 0 or info.dbname != self.database
                or (info.host, info.port, info.dbname) != (app.host, app.port, app.dbname)):
            return False
        # SELECT privilege alone does not establish visibility of all rows.
        # Check the observer's effective policy in this same snapshot.
        table = f'public."{self.table}"'
        cursor.execute(
            "SELECT current_database(), current_setting('transaction_read_only'), "
            "current_setting('transaction_isolation'), "
            "(SELECT setting::int BETWEEN 1 AND 10000 FROM pg_settings WHERE name='statement_timeout'), "
            "has_table_privilege(%s, 'INSERT, UPDATE, DELETE, TRUNCATE') "
            "OR has_any_column_privilege(%s, 'INSERT, UPDATE') "
            "OR pg_catalog.row_security_active(%s::regclass)",
            (table, table, table),
        )
        name, readonly, isolation, bounded, unsafe = cursor.fetchone()
        return (name == self.database and readonly == "on" and isolation in ("repeatable read", "serializable")
                and bounded is True and unsafe is False)

    def read(self, *, application, target=None) -> QueryResult:
        """Read one snapshot after the owning adapter establishes commit and worker barriers."""
        try:
            reason = self.mode_reason(application=application)
            if reason:
                return QueryResult(None, reason)
            # A writer can legitimately change the file before committing and
            # closing. Check the binding, then pin metadata for this read only.
            if self.dialect == "sqlite":
                before = os.stat(self.database)
                if target is not None and not os.path.samestat(target, before):
                    return QueryResult(None, "unsupported_db_mode")
                target = before
                directories = _directory_state(self.database)
            reader = self.factory()
            if reader is application or getattr(reader, "connection", None) is application:
                return QueryResult(None, "unsupported_db_mode")
            with closing(reader), closing(reader.cursor()) as cursor:
                if self.dialect == "sqlite" and not _same_directories(directories):
                    return QueryResult(None, "unsupported_db_mode")
                if not self._verified(reader, cursor, application, target):
                    return QueryResult(None, "unsupported_db_mode")
                schema, marker = ("main", "?") if self.dialect == "sqlite" else ("public", "%s")
                # Qualify the column. SQLite otherwise treats a missing
                # double-quoted identifier as a string literal in some builds.
                cursor.execute(
                    f'SELECT 1 FROM "{schema}"."{self.table}" AS target '
                    f'WHERE target."{self.column}" = {marker} LIMIT {marker}',
                    (self.subject, self.limit + 1),
                )
                # Exhaustion, including on the first fetch, is positive evidence.
                # Fetch one extra sentinel to distinguish a full page from a full read.
                for count in range(self.limit + 1):
                    row = cursor.fetchone()
                    if row is None:
                        if self.dialect == "sqlite" and not (
                            _same_file(self.database, target) and _same_directories(directories)
                        ):
                            return QueryResult(None, "unsupported_db_mode")
                        return QueryResult(count, None)
                    if type(row) is not tuple or len(row) != 1 or type(row[0]) is not int or row[0] != 1:
                        return QueryResult(None, "state_read_failed")
                return QueryResult(None, "state_read_truncated")
        except Exception:
            # Driver exceptions can include SQL, values and connection details.
            return QueryResult(None, "state_read_failed")


class PostgreSQLConnection:
    """Witness explicit top-level psycopg commit/rollback on the synchronous execute path."""

    def __init__(self, connection, window):
        self.connection = connection
        self._window = window
        self._active = False
        self.committed = False
        self._supported = (type(connection).__module__, type(connection).__name__) == ("psycopg", "Connection")
        self._check()

    def __setattr__(self, name, value):
        if name.startswith("_") or name in ("connection", "committed"):
            object.__setattr__(self, name, value)
        else:
            setattr(self.connection, name, value)

    def __getattr__(self, name):
        if name in ("cursor", "transaction", "pipeline"):
            self._window.partial("connection_untracked")
        return getattr(self.connection, name)

    def _check(self):
        # libpq transaction states IDLE, INTRANS and INERROR are 0, 2 and 3.
        if not self._supported or self.connection.autocommit:
            self._window.partial("unsupported_db_mode")
            return None
        status = self.connection.info.transaction_status
        if status not in (0, 2, 3) or self._active != (status in (2, 3)):
            self._window.partial("commit_boundary_unverified")
        return status

    def execute(self, *args, **kwargs):
        before = self._check()
        sql = args[0] if args else kwargs.get("query")
        if (type(sql) is not str or len(sql) > 65536 or ";" in sql.rstrip().removesuffix(";")
                or not re.match(r"\s*(SELECT|INSERT|UPDATE|DELETE|MERGE|WITH)\b", sql, re.I)):
            self._window.partial("commit_boundary_unverified")
        try:
            return self.connection.execute(*args, **kwargs)
        finally:
            if before == 0 and self.connection.info.transaction_status in (2, 3):
                self._active = True
                self.committed = False
                self._window.event("db.begin")

    def _end(self, method, *, commit):
        status = self._check()
        result = method()
        if status in (2, 3) and self.connection.info.transaction_status == 0:
            self._active = False
            # PostgreSQL rolls back a failed transaction even on COMMIT.
            self.committed = commit and status == 2
            self._window.event("db.commit" if self.committed else "db.rollback")
        return result

    def commit(self):
        return self._end(self.connection.commit, commit=True)

    def rollback(self):
        return self._end(self.connection.rollback, commit=False)

    def finish(self):
        if self._check() != 0:
            self._window.partial("commit_boundary_unverified")
