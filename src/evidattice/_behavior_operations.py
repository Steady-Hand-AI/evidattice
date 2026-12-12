"""Bounded observers for explicitly supplied stdlib resources."""

from collections import defaultdict, deque
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from queue import Queue
import re
import sqlite3
from threading import Lock
from time import monotonic_ns


def _error(exc):
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, OSError):
        return "transport"
    if isinstance(exc, HTTPException):
        return "protocol"
    return "exception"


class HTTPClient:
    """One synchronous HTTPConnection, from request through response headers."""

    def __init__(self, client, window):
        self._client = client
        self._window = window
        self._correlate = None
        self._started = None
        if type(client) not in (HTTPConnection, HTTPSConnection):
            window.partial("client_unverified")

    def __setattr__(self, name, value):
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._client, name, value)

    def __getattr__(self, name):
        if name in ("putrequest", "endheaders", "send"):
            self._window.partial("client_unverified")
        return getattr(self._client, name)

    def _end(self, *, status=None, error=None):
        started, self._started = self._started, None
        if started is None:
            self._window.partial("request_untracked")
            return
        self._window.event("http.attempt", elapsed_ns=monotonic_ns() - started, status=status, error=error)

    def request(self, *args, **kwargs):
        self.finish()
        headers = args[3] if len(args) > 3 else kwargs.get("headers", {})
        if self._correlate is not None:
            try:
                self._correlate(headers)
            except Exception:
                self._window.partial("correlation_failed")
        self._window.event("http.start", headers=headers)
        self._started = monotonic_ns()
        try:
            return self._client.request(*args, **kwargs)
        except BaseException as exc:
            self._end(error=_error(exc))
            raise

    def getresponse(self, *args, **kwargs):
        try:
            response = self._client.getresponse(*args, **kwargs)
        except BaseException as exc:
            self._end(error=_error(exc))
            raise
        status = getattr(response, "status", None)
        if type(status) is not int or not 100 <= status <= 999:
            self._window.partial("response_missing")
            status = None
        self._end(status=status)
        return response

    def finish(self):
        if self._started is not None:
            self._window.partial("response_missing")
            self._end(error="incomplete")

    def close(self):
        self.finish()
        return self._client.close()


class _Cursor:
    """Keep chained execute calls inside the connection's transaction observer."""

    def __init__(self, cursor, connection):
        self._cursor = cursor
        self.connection = connection

    def __setattr__(self, name, value):
        if name in ("_cursor", "connection"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._cursor, name, value)

    def __getattr__(self, name):
        return getattr(self._cursor, name)

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._cursor)

    def execute(self, *args, **kwargs):
        self.connection._execute(self._cursor.execute, args, kwargs)
        return self

    def executemany(self, *args, **kwargs):
        self.connection._execute(self._cursor.executemany, args, kwargs)
        return self

    def executescript(self, *args, **kwargs):
        self.connection._execute(self._cursor.executescript, args, kwargs, script=True)
        return self


class SQLiteConnection:
    """Observe real transaction transitions without reading application rows."""

    def __init__(self, connection, window):
        self.connection = connection
        self._window = window
        self._verified = True
        self._committed = False
        self._active = False
        self._closed = False
        if type(connection) is not sqlite3.Connection or getattr(connection, "autocommit", None) is False:
            self._unverified("unsupported_db_mode")
        self._check()

    def __setattr__(self, name, value):
        if name.startswith("_") or name == "connection":
            object.__setattr__(self, name, value)
        elif name in ("isolation_level", "autocommit"):
            # The driver can commit as part of the assignment itself. Observe
            # that transition without issuing a second operation on the client.
            self._observe(setattr, "COMMIT", (self.connection, name, value), {})
            if getattr(self.connection, "autocommit", None) is False:
                self._unverified("unsupported_db_mode")
        else:
            setattr(self.connection, name, value)

    def __getattr__(self, name):
        return getattr(self.connection, name)

    def _unverified(self, reason="commit_boundary_unverified"):
        self._verified = False
        self._window.partial(reason)

    def _check(self):
        if self._closed:
            return
        try:
            active = self.connection.in_transaction
        except (AttributeError, sqlite3.Error):
            self._unverified()
            return
        if active != self._active:
            self._unverified("connection_untracked")
            self._active = active

    @property
    def committed(self):
        self._check()
        return self._verified and self._committed and not self._active

    def _observe(self, method, command, args, kwargs):
        self._check()
        try:
            result = method(*args, **kwargs)
        except BaseException:
            # The driver can start a transaction before rejecting an INSERT.
            self._transition(command, succeeded=False)
            raise
        self._transition(command, succeeded=True)
        return result

    def _transition(self, command, *, succeeded):
        try:
            active = self.connection.in_transaction
        except (AttributeError, sqlite3.Error):
            self._unverified()
            return
        if active == self._active:
            if not active and succeeded:
                # Schema setup does not itself witness a transaction. A write
                # outside one cannot use an earlier commit as a state barrier.
                if command in ("CREATE", "DROP", "ALTER"):
                    self._committed = False
                elif command in ("INSERT", "UPDATE", "DELETE", "REPLACE", "WITH", ""):
                    self._unverified()
            return
        self._active = active
        self._committed = False
        if active and command != "SAVEPOINT":
            self._window.event("db.begin")
        elif not active and succeeded and command in ("COMMIT", "END"):
            self._committed = True
            self._window.event("db.commit")
        elif not active and succeeded and command == "ROLLBACK":
            self._window.event("db.rollback")
        else:
            self._unverified()

    def _execute(self, method, args, kwargs, *, script=False):
        # Classify a transaction end only after the native call succeeds and
        # SQLite exits its transaction. Never retain SQL or bound parameters.
        sql = args[0] if args else kwargs.get("sql")
        token = re.match(r"[\s;]*([a-zA-Z]+)\b", sql[:128]) if type(sql) is str else None
        command = token[1].upper() if token else ""
        if script:
            self._unverified()
            command = ""
        return self._observe(method, command, args, kwargs)

    def execute(self, *args, **kwargs):
        return _Cursor(self._execute(self.connection.execute, args, kwargs), self)

    def executemany(self, *args, **kwargs):
        return _Cursor(self._execute(self.connection.executemany, args, kwargs), self)

    def executescript(self, *args, **kwargs):
        return _Cursor(self._execute(self.connection.executescript, args, kwargs, script=True), self)

    def cursor(self, *args, **kwargs):
        return _Cursor(self.connection.cursor(*args, **kwargs), self)

    def __enter__(self):
        self.connection.__enter__()
        return self

    def __exit__(self, *args):
        return self._observe(self.connection.__exit__, "COMMIT" if args[0] is None else "ROLLBACK", args, {})

    def commit(self):
        return self._observe(self.connection.commit, "COMMIT", (), {})

    def rollback(self):
        return self._observe(self.connection.rollback, "ROLLBACK", (), {})

    def close(self):
        self._check()
        result = self.connection.close()
        self._closed = True
        if self._active:
            self._window.event("db.rollback")
            self._committed = self._active = False
        return result

    def finish(self):
        self._check()
        if self._active:
            self._unverified()


class WorkerQueue:
    """A FIFO queue with owned one-message workers and native task accounting."""

    def __init__(self, queue, window):
        self._queue = queue
        self._window = window
        self._lock = Lock()
        self._pending = defaultdict(deque)
        self._reserved = set()
        self._ambiguous = set()
        self._outstanding = 0
        self._next = 0
        self._busy = 0
        self._getting = 0
        self._putting = 0
        self._joined = False
        self._tracked = True
        if type(queue) is not Queue or queue.unfinished_tasks:
            self._partial("worker_untracked")

    def __getattr__(self, name):
        if name in ("get", "get_nowait", "task_done", "shutdown"):
            self._partial("worker_untracked")
        return getattr(self._queue, name)

    def _partial(self, reason, *, lost=0):
        self._tracked = False
        self._window.partial(reason, lost=lost)

    def put(self, item, *args, **kwargs):
        # Reserve before put: another thread can take the item before put
        # returns. Neither wrap the native message nor retain its contents.
        with self._lock:
            self._joined = False
            self._putting += 1
            message = None
            if self._outstanding < 4096:
                self._next += 1
                message = self._next
                entries = self._pending[id(item)]
                # Concurrent puts can insert in the opposite order to reservation.
                if entries and entries[-1] in self._reserved:
                    self._ambiguous.add(id(item))
                entries.append(message)
                self._reserved.add(message)
                self._outstanding += 1
            else:
                self._partial("messages_dropped", lost=1)
        try:
            result = self._queue.put(item, *args, **kwargs)
        except BaseException:
            with self._lock:
                self._putting -= 1
                if message is not None:
                    self._take(id(item), message)
                    self._partial("messages_dropped", lost=1)
            raise
        with self._lock:
            self._putting -= 1
            if message is not None:
                self._reserved.discard(message)
                self._window.event("messaging.enqueue", message=message)
        return result

    def put_nowait(self, item):
        return self.put(item, block=False)

    def _take(self, key, cancelled=None):
        entries = self._pending.get(key)
        if not entries or (cancelled is not None and cancelled not in entries):
            self._partial("worker_untracked")
            return None
        if cancelled is None:
            # A different get may have popped the very same object but not
            # returned yet. Keep the observations without guessing links.
            if self._getting and len(entries) > 1:
                self._ambiguous.add(key)
            message = entries.popleft()
            if key in self._ambiguous:
                self._partial("delivery_ambiguous")
                fields = {}
            else:
                fields = {"message": message}
        else:
            entries.remove(cancelled)
            message = cancelled
            fields = None
        self._reserved.discard(message)
        self._outstanding -= 1
        if not entries:
            del self._pending[key]
            self._ambiguous.discard(key)
        return fields

    def worker(self, handler):
        """Return a callable consuming one item and acknowledging in finally."""
        def run(*args, **kwargs):
            # A native join can succeed while a worker is still waiting on get.
            with self._lock:
                self._busy += 1
                self._getting += 1
            try:
                item = self._queue.get(*args, **kwargs)
            except BaseException:
                with self._lock:
                    self._getting -= 1
                    self._busy -= 1
                raise
            with self._lock:
                self._getting -= 1
                fields = self._take(id(item))
                if fields is not None:
                    self._window.event("messaging.consume", **fields)
            try:
                return handler(item)
            except BaseException:
                if fields is not None:
                    self._window.event("messaging.error", error="exception", **fields)
                raise
            finally:
                with self._lock:
                    self._busy -= 1
                    self._queue.task_done()
                    if fields is not None:
                        self._window.event("messaging.ack", **fields)

        return run

    def join(self):
        try:
            self._queue.join()
        except BaseException:
            self._partial("drain_failed")
            raise
        self._complete(True)

    def drain(self, *, timeout):
        """Wait up to timeout seconds on the same condition as Queue.join."""
        tasks = self._queue.all_tasks_done
        with tasks:
            done = tasks.wait_for(lambda: self._queue.unfinished_tasks == 0, timeout)
        self._complete(done)
        return done

    def _complete(self, done):
        with self._lock:
            self._joined = done
            if not done:
                self._partial("drain_failed")
            elif self._outstanding:
                self._partial("worker_untracked")

    @property
    def drained(self):
        return (self._tracked and self._joined and not self._busy and not self._putting
                and self._queue.unfinished_tasks == 0)

    def finish(self):
        with self._lock:
            if self._putting:
                self._partial("pending_producer")
            elif self._busy:
                self._partial("late_consumer")
            elif not self._joined:
                self._partial("drain_missing")
            elif self._outstanding or self._queue.unfinished_tasks:
                self._partial("worker_untracked")
