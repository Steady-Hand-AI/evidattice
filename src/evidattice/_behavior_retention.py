"""Admission for field-level behavior retention before SQLite or hashing."""

from __future__ import annotations

from collections.abc import Iterable
from hashlib import sha256
from itertools import islice
import json
import re
from typing import Literal, TypeAlias
from uuid import uuid4

from ._storage import insert_row
from ._values import MISSING, canonical_bytes, json_text, validate_control

BehaviorTier: TypeAlias = Literal["T0", "T1", "T2"]
FieldStatus: TypeAlias = Literal[
    "present", "missing", "not_applicable", "not_collected", "redacted", "truncated", "invalid",
]
_TIER = {"T0": 0, "T1": 1, "T2": 2}
_FIELDS = {
    "conditions": 0,
    "source_metadata": 1,
    "state": 1,
    "object.key": 1,
    "payload": 2,
    "check.actual": 2,
    "check.expected": 2,
    "check.label": 2,
}
_ABSENT = {"missing", "not_applicable", "not_collected", "redacted", "truncated", "invalid"}
_PRIVATE_NAMES = frozenset({
    "authorization", "proxyauthorization", "cookie", "setcookie", "password", "passwd", "passphrase",
    "secret", "apikey", "xapikey", "token", "accesstoken", "refreshtoken", "sessiontoken", "authtoken",
    "privatekey", "clientsecret", "credentials", "credential",
})
_PRIVATE_ASSIGNMENT = re.compile(
    r"\bBearer[ \t]+\S+|\bBasic[ \t]+[A-Za-z0-9+/=]{8,}"
    r"|\b(?:authorization|cookie|password|passphrase|api[_ -]?key|(?:access|refresh|session)[_ -]?token"
    r"|client[_ -]?secret|private[_ -]?key)\s*[:=]\s*\S|-----BEGIN [A-Z ]*PRIVATE KEY-----", re.IGNORECASE,
)
_MAX_INPUT = 65_536
_MAX_NODES = 1024
_MAX_DEPTH = 16
_JSON_ENCODER = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _pointer(path: str, key: str) -> str:
    return path + "/" + key.replace("~", "~0").replace("/", "~1")


def _disposition(status: str, reason: str) -> dict[str, str]:
    return {"status": status, "reason": reason}


class BehaviorRetention:
    """Versioned capture policy for the fields submitted to a behavior recorder."""

    def __init__(
        self, tier: BehaviorTier = "T0", allow_fields: Iterable[str] = (),
        max_field_bytes: int = 4096, deny_values: Iterable[str] = (),
    ) -> None:
        if type(tier) is not str or tier not in _TIER:
            raise ValueError("unsupported behavior retention tier")
        if type(max_field_bytes) is not int or not 1 <= max_field_bytes <= _MAX_INPUT:
            raise ValueError("behavior field byte limit is outside its supported range")
        if isinstance(allow_fields, (str, bytes)) or isinstance(deny_values, (str, bytes)):
            raise ValueError("behavior retention entries must be a collection of strings")
        self._denied = tuple(islice(deny_values, 129))
        if len(self._denied) > 128:
            raise ValueError("too many denied values")
        for denied in self._denied:
            validate_control(denied, "denied value", nonempty=True, max_bytes=4096)
        selectors = tuple(islice(allow_fields, 129))
        if len(selectors) > 128:
            raise ValueError("too many retained fields")
        for field in selectors:
            self.control(field, "retained field", nonempty=True)
            if field not in _FIELDS and not (field.startswith("state.") and len(field) > len("state.")):
                raise ValueError("unsupported behavior retention field")
        self._tier = tier
        self._allowed = frozenset(selectors)
        self._max_bytes = max_field_bytes
        policy = canonical_bytes(self._settings())
        self.policy_id = "behavior-retention-v1:" + sha256(policy).hexdigest()

    def _settings(self) -> dict:
        return {"version": 1, "tier": self._tier, "allow_fields": sorted(self._allowed),
                "max_field_bytes": self._max_bytes}

    @property
    def metadata(self) -> dict:
        return {**self._settings(), "policy_id": self.policy_id}

    def is_private(self, text: str) -> bool:
        """Check credentials and trusted ephemeral exclusions without recording the data."""
        return bool(_PRIVATE_ASSIGNMENT.search(text) or any(denied in text for denied in self._denied))

    def control(
        self, value: str | None, field: str, *, nullable: bool = False, nonempty: bool = False, max_bytes: int = 256,
    ) -> str | None:
        """Validate a structural identifier without including rejected input in diagnostics."""
        validate_control(value, field, nullable=nullable, nonempty=nonempty, max_bytes=max_bytes)
        if value is not None and self.is_private(value):
            raise ValueError("private value is unavailable for a behavior identifier")
        return value

    def reason(self, value: str | None, field: str, *, nullable: bool = False) -> str | None:
        """Retain a bounded explanation or a fixed disposition for denied text."""
        if type(value) is str and self.is_private(value):
            return "private_field"
        return self.control(value, field, nullable=nullable, nonempty=True)

    def _clean(self, value, *, reserved: str | None = None):
        fields: dict[str, dict[str, str]] = {}
        active: set[int] = set()
        remaining = _MAX_NODES

        def copy(item, path: str, depth: int):
            nonlocal remaining
            if depth > _MAX_DEPTH or not remaining:
                fields[path] = _disposition("truncated", "structure_limit")
                return MISSING
            remaining -= 1
            kind = type(item)
            if kind is str:
                if len(item) > _MAX_INPUT:
                    fields[path] = _disposition("truncated", "byte_limit")
                    return MISSING
                if self.is_private(item):
                    fields[path] = _disposition("redacted", "private_field")
                    return MISSING
                try:
                    item.encode("utf-8")
                except UnicodeError:
                    raise ValueError("behavior text must be valid UTF-8") from None
                return item
            if kind in (type(None), bool, int, float):
                return item
            if kind not in (dict, list):
                raise ValueError("unsupported behavior JSON value")
            if id(item) in active:
                raise ValueError("cyclic behavior JSON value")
            if len(item) > remaining:
                fields[path] = _disposition("truncated", "structure_limit")
                return MISSING
            active.add(id(item))
            try:
                if kind is list:
                    result = []
                    for index, child in enumerate(item):
                        copied = copy(child, _pointer(path, str(index)), depth + 1)
                        # Index identity is preserved. The separate disposition distinguishes omission from null.
                        result.append(None if copied is MISSING else copied)
                    return result
                result = {}
                for key, child in item.items():
                    if type(key) is not str:
                        raise ValueError("behavior JSON keys must be strings")
                    if len(key) > 256:
                        fields[_pointer(path, "@field")] = _disposition("truncated", "structure_limit")
                        continue
                    name = re.sub(r"[^a-z0-9]", "", key.lower())
                    if self.is_private(key) or name in _PRIVATE_NAMES:
                        label = name if name in _PRIVATE_NAMES and not self.is_private(key) else "@private"
                        fields[_pointer(path, label)] = _disposition("redacted", "private_field")
                        continue
                    if not path and key == reserved:
                        fields[_pointer(path, "@reserved")] = _disposition("invalid", "reserved_field")
                        continue
                    validate_control(key, "behavior JSON key")
                    copied = copy(child, _pointer(path, key), depth + 1)
                    if copied is not MISSING:
                        result[key] = copied
                return result
            finally:
                active.remove(id(item))

        return copy(value, "", 0), fields

    def scope_value(self, value):
        """Freeze semantic scope data and refuse any omission or truncation."""
        snapshot, fields = self._clean(value)
        if fields:
            raise ValueError("behavior scope contains unavailable fields")
        return snapshot

    def _bounded(self, value, fields):
        if value is MISSING:
            return value
        encoded_bytes = 0
        try:
            for chunk in _JSON_ENCODER.iterencode(value):
                encoded_bytes += len(chunk.encode("utf-8"))
                if encoded_bytes > self._max_bytes:
                    break
        except (TypeError, ValueError, UnicodeError):
            raise ValueError("behavior field is not encodable JSON") from None
        if encoded_bytes <= self._max_bytes:
            return value
        fields[""] = _disposition("truncated", "byte_limit")
        if type(value) is not str or self._max_bytes < 2:
            return MISSING
        # Account for UTF-8 and JSON quoting/escaping while keeping a whole-code-point prefix.
        low, high = 0, min(len(value), self._max_bytes)
        while low < high:
            middle = (low + high + 1) // 2
            if len(json_text(value[:middle]).encode("utf-8")) <= self._max_bytes:
                low = middle
            else:
                high = middle - 1
        return value[:low]

    def _retain(self, field: str, value, *, status: FieldStatus, selector: str | None = None):
        if type(status) is not str or (status != "present" and status not in _ABSENT):
            raise ValueError("unsupported behavior field status")
        if status != "present":
            if value is not MISSING:
                raise ValueError("an unavailable behavior field cannot carry a value")
            return MISSING, {"": _disposition(status, status)}
        if value is MISSING:
            return MISSING, {"": _disposition("missing", "missing")}
        if _TIER[self._tier] < _FIELDS[field]:
            return MISSING, {"": _disposition("not_collected", "tier_not_enabled")}
        if field != "conditions" and field not in self._allowed and selector not in self._allowed:
            return MISSING, {"": _disposition("not_collected", "field_not_allowed")}
        cleaned, fields = self._clean(value, reserved="_retention" if field == "conditions" else None)
        return self._bounded(cleaned, fields), fields

    def conditions(self, value):
        retained, fields = self._retain("conditions", {} if value is None else value, status="present")
        if not fields:
            return retained
        if retained is MISSING:
            return {"_retention": fields}
        wrapped = retained if type(retained) is dict else {"value": retained}
        return {**wrapped, "_retention": fields}

    def mapping(self, field: str, value):
        """Return a safe JSON value and its member dispositions."""
        retained, fields = self._retain(field, value, status="present")
        return (None if retained is MISSING else retained), fields

    def artifact(
        self, connection, scope: dict[str, str], field: str, value=MISSING, *,
        status: FieldStatus = "present", selector: str | None = None, dispositions: dict | None = None,
    ) -> str:
        """Insert one retained or unavailable field and return its artifact reference."""
        retained, fields = self._retain(field, value, status=status, selector=selector)
        if dispositions is not None:
            dispositions.update(fields)
        artifact_id = uuid4().hex
        body = None if retained is MISSING else json_text(retained)
        data = b"" if body is None else body.encode("utf-8")
        statuses = {detail["status"] for detail in fields.values()}
        insert_row(connection, "artifacts", {
            **scope, "artifact_id": artifact_id, "media_type": "application/json",
            "representation": "behavior-json/1", "policy_id": self.policy_id,
            "body_text": body, "stored_bytes": len(data),
            "stored_sha256": None if body is None else sha256(data).hexdigest(),
            "redacted": int("redacted" in statuses), "truncated": int("truncated" in statuses),
            "omitted_reason": fields[""]["reason"] if body is None else None,
        })
        return artifact_id
