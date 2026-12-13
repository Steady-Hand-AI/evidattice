"""Scoped coverage declarations and receipts for behavior capture."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from sqlite3 import Connection

from ._values import canonical_bytes


@dataclass(frozen=True, slots=True)
class BehaviorCoverage:
    """A coverage declaration scoped to one scenario execution."""

    coverage_id: str
    _run_id: str
    _execution_id: str


@dataclass(frozen=True, slots=True)
class _CoverageCompletion:
    witness_id: str
    loss_count: int
    sampled: bool
    reason: str | None
    adapter: bool = False


@dataclass(slots=True)
class _CoverageAttempt:
    """Writer admission while a coverage completion transaction is unresolved."""

    pending: int = 0
    lost: int = 0
    rolled_back: bool | None = None


@dataclass(slots=True)
class _CoverageCapture:
    """Account for downstream capture loss on a declared population."""

    source_id: str
    family: str
    # Admission and settlement update these under the writer's condition.
    pending: int = 0
    lost: int = 0
    stored: int = 0
    accepting: bool = True
    attempt: _CoverageAttempt | None = None
    completion: _CoverageCompletion | None = None
    needs_refresh: bool = False


_MAX_LOSS = 2**63 - 1
_FAMILIES = {
    "lifecycle", "check", "measurement", "http", "db", "messaging", "state", "business", "function",
}


def utc_instant(value: datetime | str) -> datetime:
    try:
        moment = datetime.fromisoformat(value) if type(value) is str else value
        if isinstance(moment, datetime) and moment.utcoffset() is not None:
            return moment.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise ValueError("coverage window bounds must be timezone-aware instants")


def coverage_family(family: str) -> str:
    if family not in _FAMILIES:
        raise ValueError("unsupported coverage family")
    return family


def coverage_json(value) -> str:
    data = canonical_bytes(value)
    if len(data) > 65_536:
        raise ValueError("coverage metadata is too large")
    return data.decode("ascii")


def validate_coverage_limits(loss_count: int, sampled: bool) -> None:
    if type(loss_count) is not int or not 0 <= loss_count <= _MAX_LOSS or type(sampled) is not bool:
        raise ValueError("coverage loss must be a nonnegative count and sampled must be boolean")


def coverage_id(coverage: BehaviorCoverage, scope: dict[str, str]) -> str:
    if (type(coverage) is not BehaviorCoverage or coverage._run_id != scope["run_id"]
            or coverage._execution_id != scope["execution_id"]):
        raise ValueError("a coverage handle must belong to this scenario execution")
    return coverage.coverage_id


def receipt_scope(
    connection: Connection, scope: dict[str, str], coverage: BehaviorCoverage, source_id: str, family: str,
) -> str:
    identifier = coverage_id(coverage, scope)
    row = connection.execute(
        "SELECT source_id, family FROM coverage WHERE run_id=? AND execution_id=? AND coverage_id=?",
        (scope["run_id"], scope["execution_id"], identifier),
    ).fetchone()
    if row != (source_id, family):
        raise ValueError("the producer is outside the declared coverage scope")
    return identifier


def record_arrival(
    connection: Connection, scope: dict[str, str], receipt: dict[str, str | int | bool | None], observed_at: str,
    *, admitted_before_completion: bool,
) -> None:
    key = (scope["run_id"], scope["execution_id"], receipt["coverage_id"])
    start, end, expected_json, available_json, completion = connection.execute(
        "SELECT window_start, window_end, expected_inputs_json, available_inputs_json, completion_event_id "
        "FROM coverage WHERE run_id=? AND execution_id=? AND coverage_id=?", key,
    ).fetchone()
    if completion is not None:
        if not admitted_before_completion:
            raise ValueError("coverage is already finalized")
        # The writer will reconcile the completed population after this transaction.
        return
    slot = receipt["input_id"]
    if slot is None or not utc_instant(start) <= utc_instant(observed_at) < utc_instant(end):
        return
    expected = json.loads(expected_json)
    available = set(json.loads(available_json))
    if slot in expected and slot not in available:
        available.add(slot)
        connection.execute(
            "UPDATE coverage SET available_inputs_json=? WHERE run_id=? AND execution_id=? AND coverage_id=?",
            (coverage_json([slot for slot in expected if slot in available]), *key),
        )


def close_coverage(
    connection: Connection,
    scope: dict[str, str],
    coverage: BehaviorCoverage,
    completion: _CoverageCompletion,
    *,
    capture_loss: int,
    pending: int,
    refresh: bool = False,
) -> str | None:
    identifier = coverage_id(coverage, scope)
    key = (scope["run_id"], scope["execution_id"], identifier)
    row = connection.execute(
        "SELECT source_id, family, window_start, window_end, expected_inputs_json, completion_event_id "
        "FROM coverage WHERE run_id=? AND execution_id=? AND coverage_id=?", key,
    ).fetchone()
    if row is None:
        raise ValueError("coverage was not declared for this execution")
    source_id, family, start, end, expected_json, prior_witness = row
    witness_id = completion.witness_id
    loss_count, sampled, reason = completion.loss_count, completion.sampled, completion.reason
    if refresh and prior_witness != witness_id:
        raise ValueError("coverage no longer has the recorded completion witness")
    if not refresh and prior_witness is not None:
        raise ValueError("coverage is already finalized")

    scope_args = (scope["run_id"], scope["execution_id"], source_id, family, identifier)
    receipts = (
        "FROM events WHERE run_id=? AND execution_id=? AND source_id=? AND family=? "
        "AND provenance='observed' AND witness_class='boundary_adapter' "
        "AND json_extract(details_json, '$.coverage.coverage_id')=?"
    )
    terminal_receipts = connection.execute(
        f"SELECT event_id, observed_at, monotonic_ns, json_extract(details_json, '$.coverage.loss_count'), "
        f"json_extract(details_json, '$.coverage.sampled') {receipts} "
        "AND json_type(details_json, '$.coverage.input_id')='null'",
        scope_args,
    )
    terminal = None
    terminal_count = 0
    witnessed = False
    for event_id, timestamp, captured_ns, observed_loss, observed_sampled in terminal_receipts:
        if captured_ns is None or type(observed_loss) is not int or observed_loss < 0 or observed_sampled not in (0, 1):
            raise ValueError("terminal receipt lacks valid timing, loss or sampling evidence")
        if terminal is None or captured_ns < terminal[0]:
            terminal = (captured_ns, timestamp)
        terminal_count += 1
        witnessed = witnessed or event_id == witness_id
        loss_count = max(loss_count, observed_loss)
        sampled = sampled or bool(observed_sampled)
    if not witnessed or terminal is None:
        raise ValueError("completion needs a terminal receipt from this coverage scope")
    terminal_ns, terminal_timestamp = terminal

    start, end, terminal_at = utc_instant(start), utc_instant(end), utc_instant(terminal_timestamp)
    expected = json.loads(expected_json)
    on_time = Counter()
    late = False
    for slot, observed_at, captured_ns in connection.execute(
        f"SELECT json_extract(details_json, '$.coverage.input_id'), observed_at, monotonic_ns {receipts} "
        "AND json_type(details_json, '$.coverage.input_id')='text'", scope_args,
    ):
        if captured_ns is None or captured_ns >= terminal_ns or not start <= utc_instant(observed_at) < end:
            late = True
        else:
            on_time[slot] += 1

    available = [slot for slot in expected if slot in on_time]
    loss_count = min(_MAX_LOSS, loss_count + capture_loss)
    if terminal_count > 1:
        reason = "conflicting_terminal_receipts"
    elif terminal_at < end:
        reason = "window_not_closed"
    elif sampled:
        reason = "sampled"
    elif loss_count:
        reason = "lost_inputs"
    elif late:
        reason = "late_inputs"
    elif on_time.keys() - set(expected):
        reason = "unexpected_inputs"
    elif any(count > 1 for count in on_time.values()):
        reason = "duplicate_inputs"
    elif available != expected and not (completion.adapter and reason):
        reason = "missing_inputs"
    elif reason is None and pending:
        reason = "pending_observations"
    status = "complete" if reason is None else "partial"
    connection.execute(
        "UPDATE coverage SET available_inputs_json=?, completion_event_id=?, status=?, loss_count=?, "
        "sampling_json=?, reason=? WHERE run_id=? AND execution_id=? AND coverage_id=?",
        (coverage_json(available), witness_id, status, loss_count, coverage_json({"sampled": sampled}), reason, *key),
    )
    return reason


def record_capture_loss(connection: Connection, scope: dict[str, str], identifier: str, count: int) -> None:
    """Persist losses that were still pending at coverage completion."""
    connection.execute(
        "UPDATE coverage SET loss_count=loss_count+min(?, ?-loss_count), "
        "status=CASE WHEN status='complete' THEN 'partial' ELSE status END, "
        "reason=CASE WHEN reason IN ('conflicting_terminal_receipts','window_not_closed','sampled') "
        "THEN reason ELSE 'lost_inputs' END WHERE run_id=? AND execution_id=? AND coverage_id=?",
        (count, _MAX_LOSS, scope["run_id"], scope["execution_id"], identifier),
    )
