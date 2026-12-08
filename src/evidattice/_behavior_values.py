"""Validate and store typed, application-reported behavior measurements."""

from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from math import isfinite
from sqlite3 import Connection
from time import monotonic_ns
from typing import Literal, TypeAlias, get_args
from uuid import uuid4

from ._storage import insert_row
from ._values import MISSING, _Missing, canonical_bytes, validate_control


MeasurementType: TypeAlias = Literal["int", "bool", "real", "decimal", "text", "null"]
MeasurementStatus: TypeAlias = Literal[
    "present", "missing", "redacted", "truncated", "invalid", "not_collected", "not_applicable"
]
MetricScale: TypeAlias = Literal["nominal", "ordinal", "interval", "ratio", "count"]
MeasurementValue: TypeAlias = int | bool | float | Decimal | str | None | _Missing

_INT_MIN = -(2**63)
_INT_MAX = 2**63 - 1
_DECIMAL_BOUND = 1024
_TEXT_BYTES = 4096
_SOURCE_ID = "application"
_WITNESS = "app_reported"
_GRAIN = "execution"
_NUMERIC_TYPES = ("int", "real", "decimal")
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
    value_type: MeasurementType, value: MeasurementValue
) -> tuple[int | None, float | None, str | None]:
    if value_type == "int" and type(value) is int and _INT_MIN <= value <= _INT_MAX:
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


def _definition_id(
    connection: Connection,
    namespace: str,
    key: str,
    version: int,
    value_type: MeasurementType,
    scale: MetricScale,
    unit: str,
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
        "is_duration": 0,
    }
    digest = sha256(canonical_bytes({**definition, **_DEFINITION_METADATA})).hexdigest()
    existing = connection.execute(
        "SELECT definition_id, value_type, scale, unit, definition_hash FROM metric_definitions "
        "WHERE namespace = ? AND metric_key = ? AND metric_version = ?",
        (namespace, key, version),
    ).fetchone()
    if existing is not None:
        definition_id, existing_type, existing_scale, existing_unit, existing_digest = existing
        if (existing_type, existing_scale, existing_unit, existing_digest) != (value_type, scale, unit, digest):
            raise ValueError("the metric version already has a different definition")
        return definition_id

    definition_id = uuid4().hex
    insert_row(connection, "metric_definitions", {
        **definition,
        **{f"{name}_json": canonical_bytes(value).decode("ascii") for name, value in _DEFINITION_METADATA.items()},
        "definition_id": definition_id,
        "definition_hash": digest,
    })
    return definition_id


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
) -> None:
    """Validate before writing a definition, witness and fact in the caller's transaction."""
    validate_control(key, "metric key", nonempty=True)
    validate_control(namespace, "metric namespace", nonempty=True)
    validate_control(unit, "metric unit", nonempty=True)
    if type(version) is not int or not 1 <= version <= _INT_MAX:
        raise ValueError("metric version must be a positive signed 64-bit integer")
    if type(value_type) is not str or value_type not in get_args(MeasurementType):
        raise ValueError("unsupported measurement value type")
    if type(status) is not str or status not in get_args(MeasurementStatus):
        raise ValueError("unsupported measurement status")
    resolved_scale: MetricScale = "nominal" if scale is None else scale
    if type(resolved_scale) is not str or resolved_scale not in get_args(MetricScale):
        raise ValueError("unsupported metric scale")
    if resolved_scale in ("interval", "ratio") and value_type not in _NUMERIC_TYPES:
        raise ValueError("interval and ratio measurements require a numeric type")
    if resolved_scale == "count" and value_type != "int":
        raise ValueError("count measurements require the int type")

    validate_control(reason, "measurement reason", nullable=status == "present", nonempty=True)
    if status == "present":
        value_int, value_real, value_text = _present_columns(value_type, value)
        if resolved_scale == "count" and value_int is not None and value_int < 0:
            raise ValueError("count measurements cannot be negative")
    else:
        if value is not MISSING and value is not None:
            raise ValueError("an unavailable measurement cannot carry a value")
        value_int = value_real = value_text = None

    definition_id = _definition_id(connection, namespace, key, version, value_type, resolved_scale, unit)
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
    })
    insert_row(connection, "measurements", {
        **scope,
        "measurement_id": uuid4().hex,
        "definition_id": definition_id,
        "subject_id": execution_id,
        "grain": _GRAIN,
        "witness_event_id": event_id,
        "origin": "declared",
        "value_type": value_type,
        "status": status,
        "value_int": value_int,
        "value_real": value_real,
        "value_text": value_text,
        "reason": reason,
    })
