from collections.abc import Mapping, Sequence, Set as AbstractSet
from os import PathLike
from typing import Generic, Literal, NotRequired, TypeAlias, TypedDict, TypeVar, overload

__all__ = ["check", "diagnose", "gate", "find_turns", "explain", "payload", "slice", "query", "runs", "schema", "snapshot"]

_Path: TypeAlias = str | PathLike[str]
_Boundary: TypeAlias = Literal["model", "host", "mcp"]
_Expected: TypeAlias = Sequence[_Boundary] | AbstractSet[_Boundary]
_AnswerScope: TypeAlias = Literal["all", "mcp"]
_Verdict: TypeAlias = Literal["pass", "fail", "unknown"]
_CaptureState: TypeAlias = Literal["unknown", "complete", "partial"]
_CloseState: TypeAlias = Literal["open", "clean", "incomplete"]
_SQLValue: TypeAlias = str | int | float | None
_SQLBinding: TypeAlias = _SQLValue | bytes | bool
_JSON: TypeAlias = _SQLValue | bool | list[_JSON] | dict[str, _JSON]
_Record: TypeAlias = dict[str, _JSON]
_Binding = TypeVar("_Binding", bound=_SQLBinding)
_Data = TypeVar("_Data")
_Status = TypeVar("_Status", bound=_Verdict)
_Item = TypeVar("_Item")

class _MinimumActivity(TypedDict, total=False):
    turns: int
    model_requests: int
    model_responses: int
    decisions: int
    tool_calls: int
    answer_occurrences: int

class _TurnFilters(TypedDict, total=False):
    condition_key: str
    host_outcome: str
    capture_state: _CaptureState
    tool_error: bool
    text_mismatch: bool
    unattributed_operation: bool
    forwarded_change: bool

class _ReadError(TypedDict):
    code: str
    reason: str
    message: str

class _Diagnostic(TypedDict):
    code: str
    path: str
    ids: _Record
    count: int | None

class _DiagnosticCounts(TypedDict):
    unknowns: int
    cutoffs: int

class _Envelope(TypedDict):
    format: Literal["mfr.inspect/1", "mfr.diagnose/1"]
    operation: str
    scope: dict[str, str]
    unknowns: list[_Diagnostic]
    cutoffs: list[_Diagnostic]
    diagnostics_omitted: _DiagnosticCounts
    untrusted_content: Literal[True]

class _Success(_Envelope, Generic[_Data]):
    ok: Literal[True]
    data: _Data
    error: None

class _Failure(_Envelope):
    ok: Literal[False]
    data: None
    error: _ReadError

_Result: TypeAlias = _Success[_Data] | _Failure

class _Coverage(TypedDict):
    producers: dict[_Boundary, str | None]
    model_complete: bool | None

class _Health(TypedDict):
    reason_counts: dict[str, int]
    complete: bool

class _Run(TypedDict):
    run_id: str
    started_at: str
    ended_at: str | None
    close_state: _CloseState
    dropped_events: int
    writer_errors: int
    coverage: _Coverage
    health: _Health

class _Turn(TypedDict):
    run_id: str
    turn_id: str
    conversation_id: str | None
    started_at: str
    ended_at: str | None
    prompt_ref: str | None
    dataset_item_id: str | None
    repeat_index: int | None
    condition_key: str
    conditions: _JSON
    host_outcome: str
    capture_state: _CaptureState
    coverage: _Coverage

class _TurnFlags(TypedDict):
    tool_error: bool
    text_mismatch: bool
    unattributed_operation: bool
    forwarded_change: bool

class _TurnItem(TypedDict):
    turn: _Turn
    counts: dict[str, int]
    flags: _TurnFlags

class _Page(TypedDict, Generic[_Item]):
    items: list[_Item]
    next_cursor: str | None
    has_more: bool

class _Call(TypedDict):
    model_call_id: str
    request_event_ids: list[str]
    response_event_ids: list[str]
    decision_event_ids: list[str]
    operation_ids: list[str]
    complete: bool | None

class _Detail(TypedDict):
    events: list[_Record]
    operations: list[_Record]
    links: list[_Record]
    artifacts: list[_Record]
    members: list[_Record]
    input_answers: list[_Record]
    produced_answers: list[_Record]
    dispatches: list[_Record]
    totals: dict[str, int]

class _HostEvent(TypedDict):
    event_id: str
    sequence: int
    kind: Literal["host.operation", "host.measurement", "host.check"]
    name: str | None
    state: str | None
    complete: bool | None
    payload_ref: str | None
    payload_retained: bool
    duration_ms: NotRequired[int | float]
    error_type: NotRequired[str]
    rerun: NotRequired[bool]
    unit: NotRequired[str]
    value_type: NotRequired[str]
    reason: NotRequired[str]

class _Explain(_TurnItem):
    calls: list[_Call]
    host_events: list[_HostEvent]
    unassigned_operations: list[_Record]
    detail: _Detail | None

class _Payload(TypedDict):
    artifact: _Record
    offset: int
    returned_bytes: int
    total_bytes: int
    text: str
    next_offset: int | None

class _Frontier(TypedDict):
    kind: str
    id: str
    depth: int
    reason: str

class _Slice(TypedDict):
    root_request_event_id: str
    runs: list[_Run]
    turns: list[_Turn]
    events: list[_Record]
    operations: list[_Record]
    links: list[_Record]
    artifacts: list[_Record]
    members: list[_Record]
    answers: list[_Record]
    complete: bool
    frontier: list[_Frontier]

class _Query(TypedDict):
    columns: list[str]
    rows: list[list[_SQLValue]]
    returned_rows: int
    has_more: bool

class _CheckItem(TypedDict):
    id: str
    required: bool
    status: _Verdict | Literal["not_applicable"]
    unit: str
    applicable: int
    observed: int
    unknown: int
    failed: int
    witnesses: list[_Record]
    witnesses_omitted: NotRequired[int]

class _CheckData(TypedDict, Generic[_Status]):
    run: _Run
    status: _Status
    items: list[_CheckItem]
    stats: dict[str, int]
    required_failures: list[str]
    required_unknowns: list[str]

class _GateExpectations(TypedDict):
    boundaries: list[_Boundary]
    min_activity: _MinimumActivity
    answers: _AnswerScope

class _GateData(_CheckData[_Status]):
    expectations: _GateExpectations
    excluded_count: int
    excluded: list[_Record]
    excluded_omitted_count: int
    mcp_answer_count: int
    answer_witnesses: list[_Record]
    answer_witnesses_omitted_count: int
    actual_activity: dict[str, int]
    evaluation_complete: Literal[True]
    all_turns_skipped: NotRequired[bool]

class _RecordedGap(TypedDict):
    code: str
    location: _Record
    observed: str
    hint: str

class _Diagnosis(TypedDict):
    run: _Run
    diagnostics: list[_RecordedGap]
    preparations: list[_Record]
    evaluated_events: int
    event_limit: int
    events_remaining: bool
    diagnostics_omitted: int
    preparations_omitted: int
    whole_run_verdict: Literal["not_evaluated"]

class _RunState(TypedDict):
    run_id: str
    close_state: _CloseState

class _Snapshot(TypedDict):
    output_path: str
    journal_mode: Literal["delete"]
    verified: Literal[True]
    source_run_states: list[_RunState]

class _OperationSchema(TypedDict):
    python: str
    cli: str
    required: list[str]
    optional_defaults: _Record
    designation: str

class _CheckStatuses(TypedDict):
    values: list[_Verdict | Literal["not_applicable"]]
    reserved: list[str]
    exits: dict[str, int]

class _GateProfile(TypedDict):
    boundaries: list[_Boundary]
    min_activity: _MinimumActivity

class _GateModelHostProfile(_GateProfile):
    boundaries_without_mcp: list[_Boundary]
    min_activity_without_decisions: _MinimumActivity

class _GateDefaultProfiles(TypedDict):
    model_and_host: _GateModelHostProfile
    mcp_only: _GateProfile
    host_only: _GateProfile

class _GateStatuses(TypedDict):
    values: list[_Verdict]
    exits: dict[str, int]
    auto_profile: Literal[True]
    default_profiles: _GateDefaultProfiles
    activity_counts: list[Literal[
        "turns", "model_requests", "model_responses", "decisions", "tool_calls", "answer_occurrences"
    ]]

class _ContentPolicy(TypedDict):
    default: Literal["metadata"]
    explicit_content: list[str]
    no_content_disables: list[str]
    conditions_max_bytes: int
    untrusted_content: Literal[True]

class _Schema(TypedDict):
    api_format: Literal["mfr.inspect/1"]
    database_schema_version: int
    package_version: str
    operations: dict[str, _OperationSchema]
    limits: _Record
    errors: dict[str, int]
    check_statuses: _CheckStatuses
    gate_statuses: _GateStatuses
    expect_boundaries: list[_Boundary]
    content_policy: _ContentPolicy

def runs(
    path: _Path, *, limit: int = 50, cursor: str | None = None,
    max_output_bytes: int = 65536, no_content: bool = False, timeout: float = 10.0,
) -> _Result[_Page[_Run]]: ...
def find_turns(
    path: _Path, run_id: str | None = None, *, filters: _TurnFilters | None = None, limit: int = 50,
    cursor: str | None = None, max_output_bytes: int = 65536, no_content: bool = False,
    timeout: float = 10.0, last: bool = False,
) -> _Result[_Page[_TurnItem]]: ...
def explain(
    path: _Path, run_id: str | None = None, turn_id: str | None = None, model_call_id: str | None = None, *,
    max_output_bytes: int = 65536, no_content: bool = False, timeout: float = 10.0,
) -> _Result[_Explain]: ...
@overload
def payload(
    path: _Path, run_id: str | None, artifact_id: str, offset: int = 0, max_bytes: int = 4096, *,
    max_output_bytes: int = 65536, no_content: bool = False, timeout: float = 10.0,
) -> _Result[_Payload]: ...
@overload
def payload(
    path: _Path, *, artifact_id: str, run_id: str | None = None, offset: int = 0, max_bytes: int = 4096,
    max_output_bytes: int = 65536, no_content: bool = False, timeout: float = 10.0,
) -> _Result[_Payload]: ...
@overload
def slice(
    path: _Path, run_id: str | None, request_event_id: str, *, limit: int = 1000, max_depth: int = 12,
    max_output_bytes: int = 65536, no_content: bool = False, timeout: float = 10.0,
) -> _Result[_Slice]: ...
@overload
def slice(
    path: _Path, *, request_event_id: str, run_id: str | None = None, limit: int = 1000, max_depth: int = 12,
    max_output_bytes: int = 65536, no_content: bool = False, timeout: float = 10.0,
) -> _Result[_Slice]: ...
@overload
def query(
    path: _Path, sql: str,
    params: Mapping[str, _SQLBinding] | list[_SQLBinding] | tuple[_SQLBinding, ...] | None = None,
    *, limit: int = 200, timeout: float = 10.0, max_output_bytes: int = 65536, no_content: bool = False,
) -> _Result[_Query]: ...
@overload
def query(
    path: _Path, sql: str, params: list[_Binding],
    *, limit: int = 200, timeout: float = 10.0, max_output_bytes: int = 65536, no_content: bool = False,
) -> _Result[_Query]: ...
def check(
    path: _Path, run_id: str | None = None, expect: _Expected | None = None, *,
    max_output_bytes: int = 65536, no_content: bool = False, timeout: float = 10.0,
) -> _Result[_CheckData[_Verdict]]: ...
def gate(
    path: _Path, run_id: str | None = None, *, expect: _Expected | None = None,
    min_activity: _MinimumActivity | None = None, answers: _AnswerScope = "all",
    max_output_bytes: int = 65536, timeout: float = 10.0,
) -> _Result[_GateData[_Verdict]]: ...
def diagnose(
    path: _Path, run_id: str | None = None, *, turn_id: str | None = None, limit: int = 50,
    max_output_bytes: int = 65536, no_content: bool = True, timeout: float = 10.0,
) -> _Result[_Diagnosis]: ...
def snapshot(path: _Path, output: _Path, *, timeout: float = 10.0, overwrite: bool = False) -> _Result[_Snapshot]: ...
def schema() -> _Success[_Schema]: ...
