"""Bounded admission and durable receipts for prepared behavior occurrences."""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
import sqlite3
from threading import Condition, Thread
from typing import Generic, Literal, TypeVar

from ._behavior_coverage import _CoverageAttempt, _CoverageCapture
from ._recorder import _ordinary_capacity_reason
from ._types import RecorderError


_Fact = TypeVar("_Fact")
_LossReason = Literal["queue_items", "queue_bytes", "storage_error", "writer_error"]
_Rejection = Literal["queue_items", "queue_bytes", "closed"]
_WriteError = Literal["invalid_fact", "storage_error", "writer_error"]
_State = Literal["rejected", "pending", "committed", "failed"]
_MAX_COUNT = (1 << 63) - 1


@dataclass(frozen=True, slots=True)
class _Failure:
    reason: _WriteError
    message: str | None = None


@dataclass(frozen=True, slots=True)
class BehaviorSubmission(Generic[_Fact]):
    """An admission receipt whose outcome becomes available after the transaction."""

    _completion: Future[_Fact | _Failure] | None
    _rejection: _Rejection | None = None

    @property
    def accepted(self) -> bool:
        """Whether the writer reserved capacity for this occurrence."""
        return self._completion is not None

    @property
    def state(self) -> _State:
        """The current admission or transaction outcome."""
        completion = self._completion
        if completion is None:
            return "rejected"
        if not completion.done():
            return "pending"
        return "failed" if isinstance(completion.result(), _Failure) else "committed"

    @property
    def reason(self) -> _Rejection | _WriteError | None:
        """A fixed code for a rejected or failed occurrence."""
        completion = self._completion
        if completion is None:
            return self._rejection
        if not completion.done():
            return None
        result = completion.result()
        return result.reason if isinstance(result, _Failure) else None

    def result(self, timeout: float | None = None) -> _Fact:
        """Wait for the durable fact or raise on rejection, failure or timeout."""
        completion = self._completion
        if completion is None:
            raise RecorderError(f"The behavior occurrence was rejected ({self._rejection}).")
        result = completion.result(timeout)
        if isinstance(result, _Failure):
            if result.reason == "invalid_fact":
                raise ValueError(result.message)
            raise RecorderError(f"The behavior occurrence failed ({result.reason}).")
        return result


@dataclass(frozen=True, slots=True)
class _Work(Generic[_Fact]):
    scope: str
    size: int
    write: Callable[[bool], _Fact]
    completion: Future[_Fact | _Failure]
    coverage: _CoverageCapture | None
    attempt: _CoverageAttempt | None
    settle_coverage: Callable[[], None] | None


class _BehaviorWriter(Generic[_Fact]):
    """Reserve one item and its encoded size until its transaction completes."""

    def __init__(self, max_items: int, max_bytes: int) -> None:
        if any(type(limit) is not int or limit <= 0 for limit in (max_items, max_bytes)):
            raise ValueError("behavior queue limits must be positive integers")
        self._max_items = max_items
        self._max_bytes = max_bytes
        self._condition = Condition()
        self._queue: deque[_Work[_Fact]] = deque()
        self._scope_items: dict[str, int] = {}
        self._items = self._bytes = 0
        self._closed = False
        self._loss_counts: dict[_LossReason, int] = {
            "queue_items": 0, "queue_bytes": 0, "storage_error": 0, "writer_error": 0,
        }
        self._thread = Thread(name="evidattice-behavior-writer", target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def admit(
        self, scope: str, size: int, write: Callable[[bool], _Fact], *, coverage: _CoverageCapture | None = None,
        settle_coverage: Callable[[], None] | None = None,
    ) -> BehaviorSubmission[_Fact]:
        with self._condition:
            if self._closed:
                return BehaviorSubmission(None, "closed")
            attempt = coverage.attempt if coverage is not None else None
            intake = attempt if attempt is not None else coverage
            reason = _ordinary_capacity_reason(
                items=self._items + 1, item_limit=self._max_items,
                used_bytes=self._bytes + size, byte_limit=self._max_bytes,
            )
            if reason is not None:
                self._note_loss(reason, intake)
                return BehaviorSubmission(None, reason)
            completion: Future[_Fact | _Failure] = Future()
            self._queue.append(_Work(scope, size, write, completion, coverage, attempt, settle_coverage))
            self._scope_items[scope] = self._scope_items.get(scope, 0) + 1
            if intake is not None:
                intake.pending += 1
            self._items += 1
            self._bytes += size
            self._condition.notify_all()
            return BehaviorSubmission(completion)

    def wait_scope(self, scope: str) -> None:
        """Wait for all admitted work in a scope whose intake has stopped."""
        with self._condition:
            self._condition.wait_for(lambda: scope not in self._scope_items)

    def stop(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        self._thread.join()

    @property
    def loss_counts(self) -> dict[_LossReason, int]:
        with self._condition:
            return {reason: count for reason, count in self._loss_counts.items() if count}

    def note_storage_failure(self) -> None:
        with self._condition:
            self._note_loss("storage_error")

    def coverage_state(self, coverage: _CoverageCapture) -> tuple[int, int]:
        with self._condition:
            return coverage.pending, coverage.lost

    def resolve_coverage_attempt(
        self, coverage: _CoverageCapture, attempt: _CoverageAttempt, *, rolled_back: bool,
    ) -> None:
        with self._condition:
            if rolled_back:
                coverage.pending += attempt.pending
                coverage.lost = min(coverage.lost + attempt.lost, _MAX_COUNT)
            attempt.rolled_back = rolled_back
            self._condition.notify_all()

    def _note_loss(self, reason: _LossReason, coverage: _CoverageCapture | _CoverageAttempt | None = None) -> None:
        self._loss_counts[reason] = min(self._loss_counts[reason] + 1, _MAX_COUNT)
        if coverage is not None:
            coverage.lost = min(coverage.lost + 1, _MAX_COUNT)

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._queue or self._closed)
                if not self._queue:
                    return
                work = self._queue.popleft()
                coverage = work.coverage
                attempt = work.attempt
                if attempt is not None:
                    self._condition.wait_for(lambda: attempt.rolled_back is not None)
                    if not attempt.rolled_back:
                        coverage = None
            result = self._write(work, coverage is not None)
            with self._condition:
                if isinstance(result, _Failure) and result.reason != "invalid_fact":
                    self._note_loss(result.reason, coverage)
                if coverage is not None:
                    coverage.pending -= 1
            if coverage is not None and work.settle_coverage is not None:
                try:
                    work.settle_coverage()
                except BaseException:
                    # The fact outcome already settled. A provisional population can be retried at scope exit.
                    with self._condition:
                        self._note_loss("writer_error")
            with self._condition:
                scope = work.scope
                self._scope_items[scope] -= 1
                if self._scope_items[scope] == 0:
                    del self._scope_items[scope]
                self._items -= 1
                self._bytes -= work.size
                work.completion.set_result(result)
                del work, result, coverage, attempt
                self._condition.notify_all()

    @staticmethod
    def _write(work: _Work[_Fact], admitted_before_completion: bool) -> _Fact | _Failure:
        try:
            return work.write(admitted_before_completion)
        except sqlite3.Error:
            return _Failure("storage_error")
        except ValueError as error:
            message = (error.args[0] if type(error) is ValueError and len(error.args) == 1
                       and type(error.args[0]) is str else "The admitted behavior occurrence is invalid.")
            return _Failure("invalid_fact", message)
        except BaseException:
            # The worker has no caller to propagate to. Resolve the receipt and
            # release its capacity even when an unexpected writer error occurs.
            return _Failure("writer_error")
