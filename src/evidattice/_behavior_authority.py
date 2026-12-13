"""Bind behavior fact authorship to capabilities supplied by recorder setup."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import KW_ONLY, dataclass, field
from typing import Literal, TYPE_CHECKING, get_args

from ._behavior_values import CUTOFF_EVENT_KINDS
from ._types import _JSONValue
from ._values import MISSING, _Missing

if TYPE_CHECKING:
    from ._behavior_coverage import BehaviorCoverage
    from ._behavior_retention import BehaviorRetention

EventFamily = Literal["lifecycle", "check", "measurement", "http", "db", "messaging", "state", "business", "function"]
ProducerMode = Literal["report", "test", "import", "declare", "observe"]

_PRODUCER_WITNESS = {
    "report": ("declared", "app_reported"),
    "test": ("declared", "test_reported"),
    "import": ("imported", "external_import"),
    "declare": ("declared", "declared"),
    "observe": ("observed", "boundary_adapter"),
}


@dataclass(frozen=True, slots=True)
class BehaviorObservation:
    """An occurrence returned by a configured independent source observer.

    A coverage handle with an input ID witnesses that input. A coverage
    handle without an input ID witnesses the scope's terminal barrier.
    """

    source_event_id: str
    _: KW_ONLY
    payload: _JSONValue | _Missing = field(default=MISSING, repr=False)
    source_metadata: _JSONValue | _Missing = field(default=MISSING, repr=False)
    coverage: BehaviorCoverage | None = None
    input_id: str | None = None
    loss_count: int = 0
    sampled: bool = False


@dataclass(frozen=True, slots=True, eq=False)
class BehaviorProducer:
    """One setup-owned capability for a source, event kind and scenario scope.

    Register the capability when creating the recorder. Matching control
    strings do not substitute for the capability object. For an observed
    fact, the configured callback supplies the occurrence and its data.
    """

    producer_id: str
    source_id: str
    family: EventFamily
    kind: str
    scenario_id: str
    _: KW_ONLY
    scenario_version: str | None = None
    mode: ProducerMode = "report"
    component: str = "behavior"
    version: int = 1
    observer: Callable[[], BehaviorObservation] | None = field(default=None, repr=False)


def _validate_event_kind(kind: str, version: int) -> None:
    if kind in CUTOFF_EVENT_KINDS.values():
        raise ValueError("timeout and deadline event kinds are reserved for witnessed wait cutoffs")
    if type(version) is not int or not 1 <= version < 2**63:
        raise ValueError("event version must be a positive signed 64-bit integer")


def _producer_registry(
    producers: Iterable[BehaviorProducer], retention: BehaviorRetention
) -> tuple[BehaviorProducer, ...]:
    """Validate complete authorizations before storing any recording metadata."""
    registered: list[BehaviorProducer] = []
    for producer in producers:
        if type(producer) is not BehaviorProducer:
            raise ValueError("configured producers must be BehaviorProducer capabilities")
        for value, name in (
            (producer.producer_id, "producer ID"), (producer.source_id, "event source ID"),
            (producer.kind, "event kind"), (producer.scenario_id, "scenario ID"),
            (producer.component, "event component"),
        ):
            retention.control(value, name, nonempty=True)
        retention.control(producer.scenario_version, "scenario version", nullable=True, nonempty=True)
        _validate_event_kind(producer.kind, producer.version)
        if producer.source_id == "application":
            raise ValueError("the application source is reserved for recorder-native events")
        if type(producer.family) is not str or producer.family not in get_args(EventFamily):
            raise ValueError("unsupported event family")
        if type(producer.mode) is not str or producer.mode not in _PRODUCER_WITNESS:
            raise ValueError("unsupported producer mode")
        if producer.mode == "observe":
            if not callable(producer.observer):
                raise ValueError("an observed source requires a configured observer")
        elif producer.observer is not None:
            raise ValueError("only an observed source may configure an observer")
        if producer in registered:
            raise ValueError("a producer capability may only be registered once")
        registered.append(producer)
    return tuple(registered)
