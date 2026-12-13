"""Validate and store typed behavior measurements."""

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from math import isfinite
from sqlite3 import Connection, Row
from time import monotonic_ns
from typing import Literal, TypeAlias, get_args
from uuid import uuid4

from ._storage import insert_row
from ._values import MISSING, _Missing, canonical_bytes, json_text, parse_original_arguments, validate_control


MeasurementType: TypeAlias = Literal["int", "bool", "real", "decimal", "text", "null"]
MeasurementStatus: TypeAlias = Literal[
    "present", "missing", "redacted", "truncated", "invalid", "not_collected", "not_applicable"
]
MetricScale: TypeAlias = Literal["nominal", "ordinal", "interval", "ratio", "count"]
MeasurementValue: TypeAlias = int | bool | float | Decimal | str | None | _Missing
DurationType: TypeAlias = Literal["int", "real", "decimal"]
DurationBound: TypeAlias = int | float | Decimal
CutoffKind: TypeAlias = Literal["timeout", "deadline"]
CUTOFF_EVENT_KINDS = {"timeout": "function.timeout", "deadline": "function.deadline"}

_INT_MIN = -(2**63)
_INT_MAX = 2**63 - 1
_DECIMAL_BOUND = 1024
_TEXT_BYTES = 4096
_SOURCE_ID = "application"
_WITNESS = "app_reported"
_WITNESS_CLASSES = ("boundary_adapter", "test_reported", _WITNESS, "external_import", "declared")
_GRAIN = "execution"
_NUMERIC_TYPES = ("int", "real", "decimal")
_DEFINITION_FIELDS = (
    "namespace", "metric_key", "metric_version", "value_type", "scale", "unit", "grain",
    "cardinality", "is_duration",
)
_DEFINITION_METADATA = {
    "aggregation": {"kind": "none"},
    "population": {"scope": "execution", "coverage": "unknown"},
    "source": {"source_id": _SOURCE_ID},
    "witness": {"class": _WITNESS},
    "retention": {"kind": "explicit"},
}


def _canonical_decimal(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("a decimal measurement must be finite")
    if abs(value.adjusted()) > 2 * _DECIMAL_BOUND:
        raise ValueError("a decimal measurement exceeds its coefficient or exponent bound")
    parts = value.as_tuple()
    exponent = parts.exponent
    if type(exponent) is not int or abs(exponent) > _DECIMAL_BOUND or len(parts.digits) > _DECIMAL_BOUND:
        raise ValueError("a decimal measurement exceeds its coefficient or exponent bound")
    if value.is_zero():
        return "0"
    # Formatting with no precision is exact and does not use Decimal's context.
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _present_columns(
    value_type: MeasurementType, value: MeasurementValue, scale: MetricScale
) -> tuple[int | None, float | None, str | None]:
    if value_type == "int" and type(value) is int and _INT_MIN <= value <= _INT_MAX:
        if scale == "count" and value < 0:
            raise ValueError("count measurements cannot be negative")
        return value, None, None
    if value_type == "bool" and type(value) is bool:
        return int(value), None, None
    if value_type == "real" and type(value) is float and isfinite(value):
        return None, value, None
    if value_type == "decimal" and type(value) is Decimal:
        return None, None, _canonical_decimal(value)
    if value_type == "text" and type(value) is str:
        validate_control(value, "text measurement", max_bytes=_TEXT_BYTES)
        return None, None, value
    if value_type == "null" and value is None:
        return None, None, None
    raise ValueError(f"invalid value for a present {value_type} measurement")


def _validate_definition_fields(namespace, key, version, value_type, unit):
    validate_control(key, "metric key", nonempty=True)
    validate_control(namespace, "metric namespace", nonempty=True)
    validate_control(unit, "metric unit", nonempty=True)
    if type(version) is not int or not 1 <= version <= _INT_MAX:
        raise ValueError("metric version must be a positive signed 64-bit integer")
    if type(value_type) is not str or value_type not in get_args(MeasurementType):
        raise ValueError("unsupported measurement value type")


def _validate_scale(value_type, scale, *, duration=False):
    if type(scale) is not str or scale not in get_args(MetricScale):
        raise ValueError("unsupported metric scale")
    if duration and (value_type not in _NUMERIC_TYPES or scale not in ("interval", "ratio")):
        raise ValueError("a duration requires a numeric type and an interval or ratio scale")
    if scale in ("interval", "ratio") and value_type not in _NUMERIC_TYPES:
        raise ValueError("interval and ratio measurements require a numeric type")
    if scale == "count" and value_type != "int":
        raise ValueError("count measurements require the int type")


def _definition_digest(definition, metadata):
    return sha256(canonical_bytes({**definition, **metadata})).hexdigest()


def validate_stored_definition(row: Row, *, censored: bool) -> tuple[MetricScale, str]:
    """Verify the stored metric definition and return its scale and source."""
    _validate_definition_fields(row["namespace"], row["metric_key"], row["metric_version"],
                                row["value_type"], row["unit"])
    _validate_scale(row["value_type"], row["scale"], duration=row["is_duration"] == 1)
    definition = {name: row[name] for name in _DEFINITION_FIELDS}
    metadata = {name: parse_original_arguments(row[f"{name}_json"]) for name in _DEFINITION_METADATA}
    if _definition_digest(definition, metadata) != row["definition_hash"]:
        raise ValueError("metric definition digest does not match its fields")
    for field in ("grain", "cardinality"):
        value = row[field]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"metric definition requires a nonempty {field}")
    for policy, field in (("aggregation", "kind"), ("population", "scope"), ("retention", "kind")):
        declaration = metadata[policy]
        value = declaration.get(field) if isinstance(declaration, dict) else None
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"metric {policy} requires a nonempty {field}")
    source = metadata["source"]
    source_id = source.get("source_id") if isinstance(source, dict) else None
    if not isinstance(source_id, str) or not source_id:
        raise ValueError("metric definition requires a fixed source")
    witness = metadata["witness"]
    witness_class = witness.get("class") if isinstance(witness, dict) else None
    if witness_class not in _WITNESS_CLASSES:
        raise ValueError("metric definition requires a supported witness class")
    if censored and (row["is_duration"] != 1 or source_id != _SOURCE_ID or witness_class != _WITNESS):
        raise ValueError("a cutoff requires an application-reported duration definition")
    return row["scale"], source_id


def _stored_decimal(text):
    if type(text) is not str or len(text) > 2 * _DECIMAL_BOUND + 1:
        raise ValueError("invalid stored decimal length or type")
    if "." not in text:
        # Canonical fixed-point output may include zeros from a positive exponent.
        exponent = len(text.removeprefix("-")) - _DECIMAL_BOUND
        if exponent > 0:
            if exponent > _DECIMAL_BOUND or not text.endswith("0" * exponent):
                raise ValueError("stored decimal exceeds its coefficient or exponent bound")
            text = f"{text[:-exponent]}e{exponent}"
    try:
        return Decimal(text)
    except InvalidOperation as error:
        raise ValueError("invalid stored decimal") from error


def _stored_value(value_type, columns):
    value_int, value_real, value_text = columns
    if value_type == "bool" and type(value_int) is int and value_int in (0, 1):
        return bool(value_int)
    if value_type == "int":
        return value_int
    if value_type == "real":
        return value_real
    if value_type == "decimal":
        return _stored_decimal(value_text)
    if value_type == "text":
        return value_text
    return None


def _duration_columns(value_type, value, scale):
    columns = _present_columns(value_type, value, scale)
    if value < 0:
        raise ValueError("a duration cannot be negative")
    return columns


def validate_stored_measurement(row: Row, scale: MetricScale, *, source_id: str) -> None:
    """Verify attribution and the exact columns required for this type and status."""
    if row["source_id"] != source_id:
        raise ValueError("measurement source does not match its metric definition")
    if row["grain"] == _GRAIN and row["subject_id"] != row["execution_id"]:
        raise ValueError("an execution-grain measurement must name its own execution")
    status, value_type = row["status"], row["value_type"]
    if status != "censored" and status not in get_args(MeasurementStatus):
        raise ValueError("unsupported measurement status")
    validate_control(row["reason"], "measurement reason", nullable=status == "present", nonempty=True)
    columns = row["value_int"], row["value_real"], row["value_text"]
    if status != "present" and columns != (None, None, None):
        raise ValueError("a measurement without an exact value cannot carry exact value columns")

    lower = row["censor_lower_int"], row["censor_lower_real"], row["censor_lower_text"]
    inclusive = row["censor_inclusive"]
    if status == "censored":
        if row["origin"] != "declared":
            raise ValueError("an application duration bound must have declared origin")
        if row["is_duration"] != 1 or type(inclusive) is not int or inclusive not in (0, 1):
            raise ValueError("a censored measurement requires a duration and an inclusivity flag")
        if lower != _duration_columns(value_type, _stored_value(value_type, lower), scale):
            raise ValueError("stored duration bound columns do not match the declared type")
        return
    if any(value is not None for value in (*lower, inclusive, row["censor_event_id"], row["censor_source_id"])):
        raise ValueError("an uncensored measurement cannot carry cutoff fields")
    if status != "present":
        return

    value = _stored_value(value_type, columns)
    value_columns = _duration_columns if row["is_duration"] == 1 else _present_columns
    if columns != value_columns(value_type, value, scale):
        raise ValueError("stored measurement columns do not match the declared type")


class _DefinitionConflict(ValueError):
    """A metric version already has incompatible semantics."""


def _definition_id(
    connection: Connection,
    namespace: str,
    key: str,
    version: int,
    value_type: MeasurementType,
    scale: MetricScale,
    unit: str,
    *,
    is_duration: bool = False,
    metadata: dict = _DEFINITION_METADATA,
) -> str:
    definition = {
        "namespace": namespace,
        "metric_key": key,
        "metric_version": version,
        "value_type": value_type,
        "scale": scale,
        "unit": unit,
        "grain": _GRAIN,
        "cardinality": "occurrences",
        "is_duration": int(is_duration),
    }
    digest = _definition_digest(definition, metadata)
    existing = connection.execute(
        "SELECT definition_id, value_type, scale, unit, definition_hash FROM metric_definitions "
        "WHERE namespace = ? AND metric_key = ? AND metric_version = ?",
        (namespace, key, version),
    ).fetchone()
    if existing is not None:
        definition_id, existing_type, existing_scale, existing_unit, existing_digest = existing
        if (existing_type, existing_scale, existing_unit, existing_digest) != (value_type, scale, unit, digest):
            raise _DefinitionConflict("the metric version already has a different definition")
        return definition_id

    definition_id = uuid4().hex
    insert_row(connection, "metric_definitions", {
        **definition,
        **{f"{name}_json": canonical_bytes(value).decode("ascii") for name, value in metadata.items()},
        "definition_id": definition_id,
        "definition_hash": digest,
    })
    return definition_id


def _measurement_fields(scope, definition_id, event_id, value_type, status, reason):
    return {
        **scope,
        "measurement_id": uuid4().hex,
        "definition_id": definition_id,
        "subject_id": scope["execution_id"],
        "grain": _GRAIN,
        "witness_event_id": event_id,
        "origin": "declared",
        "value_type": value_type,
        "status": status,
        "reason": reason,
    }


def record_adapter_counts(connection, scope, source_id, witness_id, counts, reason):
    """Store a single execution's terminal counts with their scoped boundary witness."""
    for kind, count in counts.items():
        # A snapshot supplies a single bounded row count. For other sources
        # each distinct occurrence of the selected event contributes one.
        aggregation = ({"kind": "none", "source_kind": "state.snapshot"} if kind == "state.rows"
                       else {"kind": "count", "event_kind": kind})
        metadata = {
            "aggregation": aggregation,
            "population": {"scope": "execution", "coverage": "required", "predicate": "coverage.predicate_json"},
            "source": {"source_id": source_id},
            "witness": {"class": "boundary_adapter"},
            "retention": {"kind": "structure"},
        }
        definition = _definition_id(connection, "adapter", kind, 1, "int", "count", "1", metadata=metadata)
        status = "present" if reason is None else "missing"
        value = _present_columns("int", count, "count")[0] if reason is None else None
        insert_row(connection, "measurements", {
            **_measurement_fields(scope, definition, witness_id, "int", status, reason),
            "origin": "observed", "source_id": source_id, "value_int": value,
        })


def record_censored_duration(
    connection: Connection,
    *,
    run_id: str,
    execution_id: str,
    cutoff_event_id: str,
    key: str,
    bound: DurationBound,
    value_type: DurationType,
    unit: str,
    inclusive: bool,
    reason: str,
    namespace: str,
    version: int,
    scale: MetricScale,
) -> None:
    _validate_definition_fields(namespace, key, version, value_type, unit)
    _validate_scale(value_type, scale, duration=True)
    if type(inclusive) is not bool:
        raise ValueError("duration inclusivity must be a boolean")
    validate_control(reason, "measurement reason", nonempty=True)
    lower_int, lower_real, lower_text = _duration_columns(value_type, bound, scale)
    definition_id = _definition_id(connection, namespace, key, version, value_type, scale, unit, is_duration=True)
    scope = {"run_id": run_id, "execution_id": execution_id, "source_id": _SOURCE_ID}
    insert_row(connection, "measurements", {
        **_measurement_fields(scope, definition_id, cutoff_event_id, value_type, "censored", reason),
        "is_duration": 1,
        "censor_lower_int": lower_int,
        "censor_lower_real": lower_real,
        "censor_lower_text": lower_text,
        "censor_inclusive": int(inclusive),
        "censor_event_id": cutoff_event_id,
        "censor_source_id": _SOURCE_ID,
    })


def record_measurement(
    connection: Connection,
    *,
    run_id: str,
    execution_id: str,
    key: str,
    value: MeasurementValue = MISSING,
    value_type: MeasurementType,
    status: MeasurementStatus = "present",
    reason: str | None = None,
    namespace: str = "app",
    version: int = 1,
    unit: str = "1",
    scale: MetricScale | None = None,
    duration: bool = False,
    phase: str | None = None,
) -> None:
    """Validate before writing a definition, witness and fact in the caller's transaction."""
    _validate_definition_fields(namespace, key, version, value_type, unit)
    if type(status) is not str or status not in get_args(MeasurementStatus):
        raise ValueError("unsupported measurement status")
    if type(duration) is not bool:
        raise ValueError("duration must be a boolean")
    default_scale: MetricScale = "ratio" if duration else "nominal"
    resolved_scale = default_scale if scale is None else scale
    _validate_scale(value_type, resolved_scale, duration=duration)

    validate_control(reason, "measurement reason", nullable=status == "present", nonempty=True)
    if status == "present":
        value_columns = _duration_columns if duration else _present_columns
        value_int, value_real, value_text = value_columns(value_type, value, resolved_scale)
    else:
        if value is not MISSING and value is not None:
            raise ValueError("an unavailable measurement cannot carry a value")
        value_int = value_real = value_text = None

    definition_id = _definition_id(
        connection, namespace, key, version, value_type, resolved_scale, unit, is_duration=duration,
    )
    event_id = uuid4().hex
    scope = {"run_id": run_id, "execution_id": execution_id, "source_id": _SOURCE_ID}
    insert_row(connection, "events", {
        **scope,
        "event_id": event_id,
        "source_event_id": event_id,
        "family": "measurement",
        "kind": "measurement.recorded",
        "component": "behavior",
        "provenance": "observed",
        "witness_class": _WITNESS,
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "timestamp_source": "system_utc",
        "monotonic_ns": monotonic_ns(),
        "details_json": json_text({"phase": phase} if phase is not None else {}),
    })
    insert_row(connection, "measurements", {
        **_measurement_fields(scope, definition_id, event_id, value_type, status, reason),
        "is_duration": int(duration),
        "value_int": value_int,
        "value_real": value_real,
        "value_text": value_text,
    })
