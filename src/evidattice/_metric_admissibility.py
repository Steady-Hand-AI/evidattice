"""Shared eligibility for typed metric operations across analysis contexts."""

from dataclasses import dataclass, replace
from decimal import Decimal
from math import isfinite
from typing import Literal, TypeAlias, get_args

from ._behavior_values import (
    MeasurementStatus,
    MeasurementType,
    MeasurementValue,
    MetricScale,
    _duration_columns,
    _present_columns,
    _validate_definition_fields,
    _validate_scale,
)
from ._values import MISSING, validate_control

MetricContext: TypeAlias = Literal["historical", "cross_metric", "conditional"]
MetricGrain: TypeAlias = Literal["execution", "canonical_object"]
MetricStatus: TypeAlias = MeasurementStatus | Literal["censored"]
RealTolerance: TypeAlias = int | float | Decimal
MetricOperation: TypeAlias = Literal[
    "equality", "membership", "ordering", "presence", "is_null", "difference", "sum",
    "ratio", "distinct_count", "frequency", "change", "rank", "quantile",
]
_PRESENCE_OPERATIONS = {"presence", "is_null"}
_FILTER_OPERATIONS = _PRESENCE_OPERATIONS | {"equality", "membership", "ordering"}
_EQUALITY_OPERATIONS = {"equality", "membership", "distinct_count"}
_CATEGORICAL_OPERATIONS = _EQUALITY_OPERATIONS | {"frequency", "change"}
_ORDINAL_OPERATIONS = {"ordering", "rank", "quantile"}
_QUANTITATIVE_SCALES = {"interval", "ratio", "count"}
_STATUSES = (*get_args(MeasurementStatus), "censored")


@dataclass(frozen=True)
class MetricDefinition:
    """Declared definition and canonical semantic identities used for eligibility.

    Population identifies the declared predicate, window and terminal barrier.
    Source, witness and retention identify the definition's corresponding policies.
    """

    namespace: str
    metric_key: str
    metric_version: int
    value_type: MeasurementType
    scale: MetricScale
    unit: str
    dimension: str
    grain: MetricGrain
    cardinality: Literal["occurrences", "distinct"]
    population: str
    source: str
    witness: str
    retention: str
    aggregation: Literal["none", "additive"] = "none"
    is_duration: bool = False
    ordinal_order: tuple[MeasurementValue, ...] = ()
    null_category: bool = False


@dataclass(frozen=True)
class MetricOperand:
    """A definition with a decoded value or an explicit status."""

    definition: MetricDefinition
    value: MeasurementValue
    status: MetricStatus = "present"


@dataclass(frozen=True)
class ApprovedUnitConversion:
    """An explicitly approved conversion from source unit to target unit.

    A conversion approved for a ratio or count scale must preserve its natural zero.
    """

    source_unit: str
    target_unit: str
    dimension: str


@dataclass(frozen=True)
class HistoricalCompatibility:
    """A declared semantic compatibility basis for an unordered version pair of one metric."""

    namespace: str
    metric_key: str
    versions: tuple[int, int]

    def covers(self, namespace: str, metric_key: str, version: int, other_version: int) -> bool:
        return (
            (self.namespace, self.metric_key) == (namespace, metric_key)
            and type(self.versions) is tuple
            and len(self.versions) == 2
            and all(type(number) is int for number in self.versions)
            and self.versions in ((version, other_version), (other_version, version))
        )


def _validate_operand(operand: MetricOperand) -> None:
    definition = operand.definition
    _validate_definition_fields(definition.namespace, definition.metric_key, definition.metric_version,
                                definition.value_type, definition.unit)
    _validate_scale(definition.value_type, definition.scale, duration=definition.is_duration)
    for field in ("dimension", "population", "source", "witness", "retention"):
        validate_control(getattr(definition, field), field, nonempty=True)
    if definition.grain not in get_args(MetricGrain) or definition.cardinality not in ("occurrences", "distinct"):
        raise ValueError("unsupported metric grain or cardinality")
    if definition.aggregation not in ("none", "additive") or type(definition.is_duration) is not bool:
        raise ValueError("unsupported metric aggregation or duration flag")
    if type(definition.null_category) is not bool or (
        definition.null_category and (definition.value_type, definition.scale) != ("null", "nominal")
    ):
        raise ValueError("a null category requires a nominal null definition")

    order = definition.ordinal_order
    if type(order) is not tuple or (order and definition.scale != "ordinal"):
        raise ValueError("a category order requires an ordinal definition")
    for category in order:
        _present_columns(definition.value_type, category, definition.scale)
    if len(set(order)) != len(order):
        raise ValueError("ordinal categories must be distinct")

    if operand.status not in _STATUSES:
        raise ValueError("unsupported metric status")
    if operand.status == "censored" and not definition.is_duration:
        raise ValueError("censoring requires a duration definition")
    value = operand.value
    if operand.status != "present":
        if value is not None and value is not MISSING:
            raise ValueError("an unavailable operand cannot carry an exact value")
        return
    if definition.scale == "count" and type(value) is int and value >= 0:
        # A derived count can exceed the storage limit for an individual observation.
        return
    validate_value = _duration_columns if definition.is_duration else _present_columns
    validate_value(definition.value_type, value, definition.scale)
    if order and value not in order:
        raise ValueError("value is outside the declared category order")


def _valid_tolerance(tolerance: RealTolerance | None) -> bool:
    if type(tolerance) is int:
        return tolerance >= 0
    if type(tolerance) is float:
        return isfinite(tolerance) and tolerance >= 0
    return type(tolerance) is Decimal and tolerance.is_finite() and tolerance >= 0


def _allows(
    operand: MetricOperand, operation: MetricOperation, *, disjoint: bool, tolerance: RealTolerance | None
) -> bool:
    if operation in _PRESENCE_OPERATIONS:
        return True
    if operand.status != "present":
        return False
    definition = operand.definition
    if definition.value_type == "null":
        return definition.null_category and operation in _CATEGORICAL_OPERATIONS
    if operation == "equality" and definition.value_type == "real":
        return _valid_tolerance(tolerance)
    if operation in _EQUALITY_OPERATIONS:
        return True
    if definition.scale == "nominal":
        return operation in _CATEGORICAL_OPERATIONS
    if definition.scale == "ordinal":
        return bool(definition.ordinal_order) and operation in _ORDINAL_OPERATIONS
    if operation in ("ordering", "difference"):
        return definition.scale in _QUANTITATIVE_SCALES
    if operation == "ratio":
        return definition.scale in ("ratio", "count")
    if operation == "sum":
        return (definition.scale == "count" and disjoint is True) or (
            definition.scale == "ratio" and definition.aggregation == "additive"
        )
    return False


def metric_admissible(
    context: MetricContext,
    operation: MetricOperation,
    left: MetricOperand,
    right: MetricOperand,
    *,
    target_grain: MetricGrain | None = None,
    applicable: bool = False,
    rows_aligned: bool = False,
    right_operation: MetricOperation | None = None,
    disjoint: bool = False,
    conversion: ApprovedUnitConversion | None = None,
    compatibility: HistoricalCompatibility | None = None,
    tolerance: RealTolerance | None = None,
    right_tolerance: RealTolerance | None = None,
) -> bool:
    """Decide eligibility without evaluating a predicate or converting a value.

    Cross-metric rules supply the target grain and evidence of applicability.
    Conditional analysis supplies row alignment and the operation on each column.
    Historical comparisons across versions require a basis for that metric and
    pair or an approved conversion needed for the operands' different units.
    Real equality requires a finite, nonnegative tolerance in the left unit
    for a historical or cross-metric pair. For conditional comparisons,
    tolerance and right_tolerance apply independently in each column's unit.
    A count sum requires disjoint occurrence IDs or disjoint distinct keys,
    according to cardinality. A conversion, when needed, is directional from
    the right unit to the left unit. Presence and null predicates can be
    eligible even when their eventual truth is unknown.
    """
    try:
        _validate_operand(left)
        _validate_operand(right)
    except ValueError:
        return False

    first, second = left.definition, right.definition
    first_version = (first.namespace, first.metric_key, first.metric_version)
    second_version = (second.namespace, second.metric_key, second.metric_version)
    if first_version == second_version and first != second:
        return False
    if first.grain != second.grain or (target_grain is not None and target_grain != first.grain):
        return False
    if context == "conditional":
        return (
            rows_aligned is True
            and operation in _FILTER_OPERATIONS
            and right_operation is not None
            and right_operation in _FILTER_OPERATIONS
            and _allows(left, operation, disjoint=False, tolerance=tolerance)
            and _allows(right, right_operation, disjoint=False, tolerance=right_tolerance)
        )

    if (first.dimension, first.value_type, first.scale) != (second.dimension, second.value_type, second.scale):
        return False
    needs_conversion = first.unit != second.unit
    if needs_conversion and conversion != ApprovedUnitConversion(second.unit, first.unit, first.dimension):
        return False
    if context == "historical":
        if first != replace(second, metric_version=first.metric_version, unit=first.unit):
            return False
        if first.metric_version != second.metric_version and not needs_conversion:
            if not isinstance(compatibility, HistoricalCompatibility) or not compatibility.covers(
                first.namespace, first.metric_key, first.metric_version, second.metric_version
            ):
                return False
    elif context == "cross_metric":
        if target_grain is None or applicable is not True:
            return False
        if operation in _ORDINAL_OPERATIONS and first.ordinal_order != second.ordinal_order:
            return False
        if operation == "sum" and first.scale == "count" and first.cardinality != second.cardinality:
            return False
    else:
        return False

    return (
        _allows(left, operation, disjoint=disjoint, tolerance=tolerance)
        and _allows(right, operation, disjoint=disjoint, tolerance=tolerance)
        and (operation != "ratio" or right.value != 0)
    )
