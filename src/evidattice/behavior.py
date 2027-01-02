"""Record scoped Python scenarios, operations, measurements and checks into schema 6."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from decimal import Decimal
import logging
import math
import os
from pathlib import Path
from threading import Lock
import time
from types import TracebackType
from typing import Any, Literal

from ._config import boolean, choice, limits_config, timeout_seconds
from ._recorder import Recorder
from ._types import CaptureResult, CaptureScope, CloseResult, Health, _CaptureMode, _JSONValue
from ._values import (
    InvalidInput,
    MISSING,
    canonical_decimal,
    freeze,
    json_text,
    normalize_local_payload,
    validate_control,
)

__all__ = ["BehaviorRecorder"]

_logger = logging.getLogger(__name__)
_MEASUREMENT_STATES = ("present", "missing", "redacted", "censored")
_CHECK_STATES = ("pass", "fail", "unknown", "not_applicable", "skip")
_MeasurementState = Literal["present", "missing", "redacted", "censored"]
_CheckState = Literal["pass", "fail", "unknown", "not_applicable", "skip"]


def _bounded_control(text: str) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) > 256:
        encoded = encoded[:256]
    return encoded.decode("utf-8", errors="ignore")


def _prepare_payload(payload: Any) -> Any:
    if payload is MISSING:
        return MISSING
    normalized = normalize_local_payload(payload)
    return payload if normalized is MISSING else normalized


class BehaviorRecorder:
    """Thin facade over core Recorder for Python scenarios in canonical schema 6."""

    def __init__(
        self,
        path: str | os.PathLike[str] | None = "evidattice.sqlite",
        *,
        capture: _CaptureMode = "content",
        mode: Literal["append", "exclusive", "overwrite"] = "append",
        environment: _JSONValue = None,
        limits: Mapping[str, int] | None = None,
        enabled: bool = True,
    ) -> None:
        boolean(enabled, "enabled")
        choice(capture, ("content", "metadata"), "capture mode")
        choice(mode, ("append", "exclusive", "overwrite"), "mode")
        limits_config(limits)
        frozen_env = freeze({} if environment is None else environment)
        if frozen_env is MISSING:
            raise ValueError("environment must be declared JSON")
        try:
            json_text(frozen_env).encode("utf-8")
        except UnicodeError as error:
            raise InvalidInput("environment must encode as UTF-8") from error
        self._pid: int = os.getpid()
        self._lock = Lock()
        self._active_scenarios: int = 0
        self._closed: bool = False
        self._backpressure: bool = limits is None
        self._recorder: Recorder | None
        self._path: Path | None
        if not enabled or path is None:
            self._recorder = None
            self._path = None
        else:
            effective_limits: Mapping[str, int] = (
                {"ordinary_items": 4096, "batch_items": 256} if limits is None else limits
            )
            self._recorder = Recorder(
                path,
                capture=capture,
                coverage={"producers": {"model": None, "host": "evidattice.behavior", "mcp": None}},
                environment=frozen_env,
                limits=effective_limits,
                mode=mode,
            )
            self._path = self._recorder.path

    def _wait_for_capacity(self, recorder: Recorder) -> None:
        if not self._backpressure or not recorder._in_creator_process():
            return
        raw: Any = recorder
        item_hwm = max(1, raw._limits["ordinary_items"] // 2)
        byte_hwm = max(1, raw._limits["ordinary_bytes"] // 2)
        deadline = time.monotonic() + 30.0
        with recorder._condition:
            while (
                recorder._state == "accepting"
                and raw._ordinary_slots > 0
                and (raw._ordinary_slots >= item_hwm or raw._ordinary_bytes >= byte_hwm)
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                recorder._condition.wait(min(0.25, remaining))

    def _require_owner(self) -> None:
        if os.getpid() != self._pid:
            raise RuntimeError("Use the behavior recorder from its creating process.")

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def run_id(self) -> str | None:
        return None if self._recorder is None else self._recorder.run_id

    def health(self) -> Health | None:
        self._require_owner()
        return None if self._recorder is None else self._recorder.health()

    def __enter__(self) -> BehaviorRecorder:
        self._require_owner()
        with self._lock:
            if self._closed:
                raise RuntimeError("The behavior recorder is closed.")
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        try:
            self.close()
        except Exception:
            if exc_type is None:
                raise

    @contextmanager
    def scenario(self, name: str, *, version: str = "1",
                 conditions: Mapping[str, Any] | None = None,
                 repeat_index: int | None = None) -> Iterator[_Scenario]:
        """Scope operations, measurements and checks to one recorded turn."""
        self._require_owner()
        validate_control(name, "scenario name", nonempty=True)
        validate_control(version, "scenario version", nonempty=True)
        if conditions is not None and not isinstance(conditions, Mapping):
            raise TypeError("conditions must be a mapping or None")
        merged: dict[str, Any] = {"version": version, **(dict(conditions) if conditions is not None else {})}
        with self._lock:
            if self._closed:
                raise RuntimeError("The behavior recorder is closed.")
            self._active_scenarios += 1
        try:
            if self._recorder is None:
                active = _Scenario(self, None, None)
                try:
                    yield active
                finally:
                    with self._lock:
                        active._active = False
            else:
                self._wait_for_capacity(self._recorder)
                with self._recorder.turn(name, conditions=merged, dataset_item_id=name,
                                         repeat_index=repeat_index) as entered:
                    active = _Scenario(self, entered.scope, entered.receipt.turn_id)
                    try:
                        yield active
                    finally:
                        with self._lock:
                            active._active = False
                        self._wait_for_capacity(self._recorder)
        finally:
            with self._lock:
                self._active_scenarios -= 1

    def close(self, timeout: float = 5.0) -> CloseResult | None:
        """Stop capture, drain queued observations and report file portability."""
        self._require_owner()
        timeout = timeout_seconds(timeout)
        with self._lock:
            if self._active_scenarios:
                raise RuntimeError("Exit all behavior scenarios before closing the recording.")
            self._closed = True
        return None if self._recorder is None else self._recorder.close(timeout=timeout)

    async def aclose(self, timeout: float = 5.0) -> CloseResult | None:
        """Await capture shutdown and file portability without blocking the event loop."""
        self._require_owner()
        timeout = timeout_seconds(timeout)
        with self._lock:
            if self._active_scenarios:
                raise RuntimeError("Exit all behavior scenarios before closing the recording.")
            self._closed = True
        return None if self._recorder is None else await self._recorder.aclose(timeout=timeout)

    def finalize(self, timeout: float = 5.0) -> CloseResult | None:
        """Retry finalizing the recording after the writer stops."""
        self._require_owner()
        timeout = timeout_seconds(timeout)
        return None if self._recorder is None else self._recorder.finalize(timeout=timeout)


class _Scenario:
    """An active recorded scenario backed by a core turn."""

    def __init__(self, owner: BehaviorRecorder, scope: CaptureScope | None, turn_id: str | None) -> None:
        self._owner = owner
        self._scope = scope
        self._turn_id = turn_id
        self._active = True

    @property
    def turn_id(self) -> str | None:
        return self._turn_id

    def _require_active(self) -> None:
        self._owner._require_owner()
        with self._owner._lock:
            if not self._active:
                raise RuntimeError("Record behavior inside its scenario context.")

    def _observe(self, kind: Literal["host.operation", "host.measurement", "host.check"],
                 payload: Any, facts: dict[str, Any]) -> CaptureResult:
        recorder = self._owner._recorder
        if recorder is None or self._scope is None:
            return CaptureResult("rejected", "recorder_closed", turn_id=None)
        try:
            self._owner._wait_for_capacity(recorder)
            return recorder.observe(kind, scope=self._scope, payload=_prepare_payload(payload), facts=facts)
        except Exception:
            _logger.warning("Evidattice could not record behavior observation %r.", kind)
            return CaptureResult("rejected", "writer_failed", turn_id=self._turn_id)

    @contextmanager
    def operation(self, name: str, payload: Any = MISSING) -> Iterator[None]:
        """Time a Python operation and emit a host.operation event on exit."""
        self._require_active()
        validate_control(name, "operation name", nonempty=True)
        started = time.monotonic_ns()
        state, error_type = "ok", None
        try:
            yield
        except BaseException as error:
            error_type = _bounded_control(type(error).__qualname__)
            state = ("timeout" if isinstance(error, TimeoutError)
                     else "cancelled" if isinstance(error, asyncio.CancelledError) else "error")
            raise
        finally:
            facts: dict[str, Any] = {
                "name": name, "state": state,
                "duration_ms": max(0.0, (time.monotonic_ns() - started) / 1_000_000),
            }
            if error_type is not None:
                facts["error_type"] = error_type
            self._observe("host.operation", payload, facts)

    def observe_call(self, name: str, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """Invoke fn(*args, **kwargs) inside an operation and return its exact result."""
        with self.operation(name):
            return fn(*args, **kwargs)

    def measure(self, name: str, value: Any = MISSING, *,
                unit: str | None = None, value_type: str | None = None,
                state: _MeasurementState = "present", reason: str | None = None) -> CaptureResult:
        """Record a typed host.measurement observation."""
        self._require_active()
        validate_control(name, "measurement name", nonempty=True)
        choice(state, _MEASUREMENT_STATES, "measurement state")
        validate_control(unit, "unit", nullable=True)
        validate_control(value_type, "value_type", nullable=True)
        validate_control(reason, "reason", nullable=True)
        payload: Any = value
        resolved_type = value_type
        if isinstance(value, Decimal):
            payload = canonical_decimal(value)
            if resolved_type is None:
                resolved_type = "decimal"
        elif isinstance(value, float) and not math.isfinite(value):
            raise ValueError("measurement value must be finite")
        facts: dict[str, Any] = {"name": name, "state": state}
        for key, item in (("unit", unit), ("value_type", resolved_type), ("reason", reason)):
            if item is not None:
                facts[key] = item
        return self._observe("host.measurement", payload, facts)

    def check(self, name: str, state: _CheckState = "pass", *, reason: str | None = None,
              payload: Any = MISSING) -> CaptureResult:
        """Record a host.check observation."""
        self._require_active()
        validate_control(name, "check name", nonempty=True)
        choice(state, _CHECK_STATES, "check state")
        validate_control(reason, "reason", nullable=True)
        facts: dict[str, Any] = {"name": name, "state": state}
        if reason is not None:
            facts["reason"] = reason
        return self._observe("host.check", payload, facts)
