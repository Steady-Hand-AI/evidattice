"""Immutable public receipts and internal ownership records."""
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
import json
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Protocol, TypeAlias

if TYPE_CHECKING:
    from _collections_abc import dict_items
    from typing import TypedDict

    from typing_extensions import ReadOnly


class _JSONObjectView(Protocol):
    def items(self) -> "dict_items[str, _JSONValue]": ...


class _JSONArrayView(Protocol):
    def copy(self) -> list[Any]: ...
    def __iter__(self) -> Iterator["_JSONValue"]: ...


# Mypy models user-defined TypedDict records with these declaration attributes.
# Its items view exposes object values, so freeze still validates their contents.
class _JSONTypedDictView(Protocol):
    __required_keys__: ClassVar[frozenset[str]]
    __optional_keys__: ClassVar[frozenset[str]]

    def items(self) -> "dict_items[str, object]": ...


# The concrete builtin views allow covariant reads from typed containers such
# as dict[str, str] and list[str]. The nominal arms give literals a recursive
# context. The recorder still validates exact builtin types and value bounds.
_JSONObject: TypeAlias = dict[str, "_JSONValue"] | _JSONObjectView
_JSONValue: TypeAlias = (
    _JSONObject | _JSONTypedDictView | list["_JSONValue"] | _JSONArrayView | str | int | float | bool | None
)
_CaptureMode: TypeAlias = Literal["content", "metadata"]
_Retention: TypeAlias = Mapping[str, object]
_RetentionPolicy: TypeAlias = Callable[[str, Any, dict[str, Any]], _Retention]


if TYPE_CHECKING:
    # Recorder inputs are read before freezing. Read-only keys let a host use
    # narrower field types without giving the recorder permission to mutate them.
    # Mypy matches every declared key even if it is optional, so the structural
    # input shapes declare only keys required by the recorder for that form.
    class _CoverageProducers(TypedDict):
        host: ReadOnly[str | None]
        mcp: ReadOnly[str | None]
        model: ReadOnly[str | None]

    class _CoverageRecord(TypedDict):
        producers: ReadOnly[_JSONObject | _CoverageProducers]

    class _TerminalErrorRecord(TypedDict):
        origin: ReadOnly[str]
        type: ReadOnly[str]
        code: ReadOnly[int | None]

    class _OmissionPolicy(TypedDict):
        policy_id: ReadOnly[str]
        omitted_reason: ReadOnly[str]

    class _RetainedPolicy(TypedDict):
        policy_id: ReadOnly[str]
        retained: ReadOnly[_JSONValue]

    _OperationRetentionRecord: TypeAlias = _OmissionPolicy | _RetainedPolicy
    _CoverageInput: TypeAlias = _JSONObject | _CoverageRecord
    _TerminalErrorInput: TypeAlias = _JSONObject | _TerminalErrorRecord
    _OperationRetentionInput: TypeAlias = _JSONObject | _OperationRetentionRecord

    class _OptionalObservationFacts(TypedDict):
        """Application records for observation kinds with no required facts."""

    class _ModelToolCallFacts(TypedDict):
        name: ReadOnly[str | None]

    class _CacheServedFacts(TypedDict):
        owner: ReadOnly[str]

    class _HostOperationFacts(TypedDict):
        name: ReadOnly[str]

    class _HostMeasurementFacts(TypedDict):
        name: ReadOnly[str]

    class _HostCheckFacts(TypedDict):
        name: ReadOnly[str]
        state: ReadOnly[str]

    # Give dict literals a context for the one fact allowed to contain
    # arbitrary provider objects. The recorder normalizes it before freezing.
    class _ModelResponseFacts(TypedDict, total=False):
        complete: ReadOnly[bool]
        retention: ReadOnly[_OperationRetentionInput | None]
        instance_id: ReadOnly[str | None]
        model_call_id: ReadOnly[str | None]
        state: ReadOnly[str]
        usage: ReadOnly[object]

    _ObservationFactsInput: TypeAlias = (
        _JSONObject
        | _OptionalObservationFacts
        | _ModelToolCallFacts
        | _ModelResponseFacts
        | _HostOperationFacts
        | _HostMeasurementFacts
        | _HostCheckFacts
        | _CacheServedFacts
    )
else:
    _CoverageInput: TypeAlias = _JSONObject
    _TerminalErrorInput: TypeAlias = _JSONObject
    _OperationRetentionInput: TypeAlias = _JSONObject
    _OptionalObservationFacts: TypeAlias = _JSONObject
    _ModelToolCallFacts: TypeAlias = _JSONObject
    _ModelResponseFacts: TypeAlias = _JSONObject
    _HostOperationFacts: TypeAlias = _JSONObject
    _HostMeasurementFacts: TypeAlias = _JSONObject
    _HostCheckFacts: TypeAlias = _JSONObject
    _CacheServedFacts: TypeAlias = _JSONObject
    _ObservationFactsInput: TypeAlias = _JSONObject


class RecorderError(RuntimeError):
    """The new recording could not be initialized."""


@dataclass(frozen=True)
class CaptureResult:
    """Capture admission status, with IDs, ticket and losses when available."""

    status: Literal["accepted", "rejected", "closed"]
    reason: str | None = None
    event_id: str | None = None
    turn_id: str | None = None
    model_call_id: str | None = None
    decision_id: str | None = None
    operation_id: str | None = None
    ticket: "Ticket | None" = None
    losses: tuple[str, ...] = ()


@dataclass(frozen=True)
class CaptureScope:
    """Recorder-issued run, turn and dispatch attribution for later observations."""

    run_id: str
    turn_id: str | None
    dispatch_event_id: str | None
    _disabled: bool = field(repr=False)
    _seal: bytes = field(repr=False)


@dataclass(frozen=True)
class Capacity:
    """Current and maximum bytes and slots in a recorder admission pool."""

    used_bytes: int
    max_bytes: int
    used_slots: int
    max_slots: int


@dataclass(frozen=True)
class Health:
    """Recorder state, capture losses, operation count and admission capacity."""

    state: Literal["accepting", "stopped", "failed", "wrong_process"]
    dropped_events: int
    writer_errors: int
    reason_counts: Mapping[str, int]
    open_operations: int
    ordinary: Capacity
    completion: Capacity


@dataclass(frozen=True)
class CloseResult:
    """Shutdown progress and whether the recording can be read on its own."""

    writer_stopped: bool
    run_close_state: Literal["open", "clean", "incomplete"] | None
    portable: bool
    reason: str | None


@dataclass(frozen=True)
class Identity:
    category: str
    key: str
    encoded: bytes


@dataclass(frozen=True)
class Bundle:
    """Frozen encoded ownership; decoded working objects are writer-local."""
    encoded: bytes
    bodies: tuple[tuple[int, bytes], ...]
    kind: str
    turn_id: str | None
    identities: tuple[Identity, ...]
    receipt: CaptureResult
    is_event: bool
    losses: tuple[str, ...]
    partial: bool
    ticket: Any
    terminal: bool
    optional: bytes
    admitted_at: float = 0.0

    @property
    def metadata_bytes(self):
        return len(self.encoded) + sum(len(item.encoded) for item in self.identities)

    @property
    def body_bytes(self):
        return sum(len(body) for _, body in self.bodies)

    @property
    def size(self):
        return self.metadata_bytes + self.body_bytes + len(self.optional)

    @property
    def ordinary_charge(self):
        return self.body_bytes + len(self.optional) if self.terminal else self.size

    def decode(self):
        value = json.loads(self.encoded)
        if self.optional:
            value["artifacts"] = json.loads(self.optional)
        for index, body in self.bodies:
            value["artifacts"][index]["body_text"] = body.decode("utf-8")
        return value


class Ticket:
    """Pass this recorder-issued operation ticket to finish_operation once."""
    __slots__ = ("owner", "operation_id", "encoded", "phase", "reserved")

    def __init__(self, owner, operation_id, encoded):
        self.owner = owner
        self.operation_id = operation_id
        self.encoded = encoded
        self.phase = "new"
        self.reserved = False


class CaptureRejected(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class LogicalRejection(Exception):
    """An explicitly recognized transition rejection, never a SQLite error."""
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)
