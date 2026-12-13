"""Admission for field-level behavior retention before SQLite or hashing."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from hashlib import sha256
from itertools import islice
import json
import re
from typing import Literal, TypeAlias
from uuid import uuid4

from ._storage import insert_row
from ._values import MISSING, canonical_bytes, json_text, pointer_tokens, validate_control, validate_pointer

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
_EXACT_VALUE_FIELDS = {"check.label", "object.key"}
_ABSENT = {"missing", "not_applicable", "not_collected", "redacted", "truncated", "invalid"}
_PRIVATE_NAMES = frozenset({
    "authorization", "proxyauthorization", "cookie", "setcookie", "password", "passwd", "passphrase",
    "secret", "apikey", "xapikey", "token", "accesstoken", "refreshtoken", "sessiontoken", "authtoken",
    "privatekey", "clientsecret", "credentials", "credential",
})
_PRIVATE_ASSIGNMENT = re.compile(
    r"\bBearer[ \t]+\S+|\bBasic[ \t]+[A-Za-z0-9+/=]{8,}"
    r"|\b(?:authorization|cookie|password|passphrase|api[_ -]?key|token|(?:access|refresh|session)[_ -]?token"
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
        *, allow_members: Mapping[str, Iterable[str]] | None = None,
        allow_values: Mapping[str, Iterable[str]] | None = None,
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
        self._members = self._member_grants(allow_members)
        self._values = self._value_grants(allow_values)
        self._max_bytes = max_field_bytes
        eligible_values = {
            field: sorted(values) for field, values in self._values.items() if _TIER[tier] >= _FIELDS[field]
        }
        policy = canonical_bytes({"settings": self._settings(), "eligible_values": eligible_values})
        self.policy_id = "behavior-retention-v3:" + sha256(policy).hexdigest()

    def _member_grants(self, config: Mapping[str, Iterable[str]] | None) -> dict[str, frozenset[str]]:
        if config is None:
            return {}
        if not isinstance(config, Mapping) or len(config) > 128:
            raise ValueError("behavior member grants must be a mapping of fields to paths")
        grants = {}
        remaining = 128
        for field, members in config.items():
            self.control(field, "retained member field", nonempty=True)
            if field != "payload" and not (field.startswith("state.") and len(field) > len("state.")):
                raise ValueError("behavior member grants require a named state projection or payload")
            if not isinstance(members, Iterable) or isinstance(members, (str, bytes)):
                raise ValueError("behavior member paths must be a collection")
            paths = tuple(islice(members, remaining + 1))
            if len(paths) > remaining:
                raise ValueError("too many retained member paths")
            remaining -= len(paths)
            for path in paths:
                validate_pointer(path, allow_root=False)
                tokens = pointer_tokens(path)
                if len(tokens) > _MAX_DEPTH:
                    raise ValueError("behavior member path exceeds the nesting limit")
                for token in tokens:
                    self.control(token, "retained member key")
            grants[field] = frozenset(paths)
        return grants

    def _value_grants(self, config: Mapping[str, Iterable[str]] | None) -> dict[str, frozenset[str]]:
        if config is None:
            return {}
        if not isinstance(config, Mapping) or len(config) > len(_EXACT_VALUE_FIELDS):
            raise ValueError("behavior value grants must map eligible fields to approved strings")
        grants = {}
        for field, values in config.items():
            if field not in _EXACT_VALUE_FIELDS:
                raise ValueError("behavior value grants require check.label or object.key")
            if not isinstance(values, Iterable) or isinstance(values, (str, bytes)):
                raise ValueError("approved behavior values must be a collection of strings")
            choices = tuple(islice(values, 129))
            if len(choices) > 128:
                raise ValueError("too many approved behavior values")
            for value in choices:
                self.control(value, "approved behavior value", nonempty=field == "object.key",
                             max_bytes=256 if field == "object.key" else _MAX_INPUT)
            grants[field] = frozenset(choices)
        return grants

    def _settings(self) -> dict:
        settings = {"version": 3, "tier": self._tier, "allow_fields": sorted(self._allowed),
                    "max_field_bytes": self._max_bytes}
        if self._members:
            settings["allow_members"] = {field: sorted(paths) for field, paths in self._members.items()}
        if self._values:
            # Published metadata must not bypass a value's tier or byte limit.
            settings["value_grant_counts"] = {field: len(values) for field, values in self._values.items()}
        return settings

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

    def reason(
        self, value: str | None, field: str, *, nullable: bool = False, code: str | None = None,
    ) -> str | None:
        """Validate caller text and return only the supplied structural reason code."""
        validate_control(value, field, nullable=nullable, nonempty=True)
        return None if value is None else code

    def _clean(self, value, *, reserved: str | None = None, member_paths: frozenset[str] | None = None):
        fields: dict[str, dict[str, str]] = {}
        active: set[int] = set()
        remaining = _MAX_NODES
        selected = member_paths or frozenset()
        ancestors = {""}
        for member in selected:
            ancestors.update(member[:index] for index, char in enumerate(member) if char == "/")

        def copy(item, path: str, depth: int, selecting: bool):
            nonlocal remaining
            if depth > _MAX_DEPTH or not remaining:
                fields[path] = _disposition("truncated", "structure_limit")
                return MISSING
            remaining -= 1
            kind = type(item)
            if selecting:
                if path in selected:
                    selecting = False
                elif path not in ancestors or kind not in (dict, list):
                    fields[path] = _disposition("not_collected", "member_not_allowed")
                    return MISSING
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
                        copied = copy(child, _pointer(path, str(index)), depth + 1, selecting)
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
                    copied = copy(child, _pointer(path, key), depth + 1, selecting)
                    if copied is not MISSING:
                        result[key] = copied
                return result
            finally:
                active.remove(id(item))

        return copy(value, "", 0, member_paths is not None), fields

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
        member_paths = self._members.get(selector or field)
        if field in _EXACT_VALUE_FIELDS:
            if type(value) is not str:
                raise ValueError("behavior value grants apply to strings")
            if len(value) <= _MAX_INPUT and self.is_private(value):
                return MISSING, {"": _disposition("redacted", "private_field")}
            if value not in self._values.get(field, ()):
                return MISSING, {"": _disposition("not_collected", "value_not_allowed")}
        elif (field != "conditions" and member_paths is None
              and field not in self._allowed and selector not in self._allowed):
            return MISSING, {"": _disposition("not_collected", "field_not_allowed")}
        cleaned, fields = self._clean(value, reserved="_retention" if field == "conditions" else None,
                                      member_paths=member_paths)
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
        row = self.prepare_artifact(scope, field, value, status=status, selector=selector, dispositions=dispositions)
        insert_row(connection, "artifacts", row)
        return row["artifact_id"]

    def prepare_artifact(
        self, scope: dict[str, str], field: str, value=MISSING, *,
        status: FieldStatus = "present", selector: str | None = None, dispositions: dict | None = None,
    ) -> dict:
        """Prepare only retained fields and their storage metadata."""
        retained, fields = self._retain(field, value, status=status, selector=selector)
        if dispositions is not None:
            dispositions.update(fields)
        artifact_id = uuid4().hex
        body = None if retained is MISSING else json_text(retained)
        data = b"" if body is None else body.encode("utf-8")
        statuses = {detail["status"] for detail in fields.values()}
        redacted = "redacted" in statuses or any(detail["reason"] == "member_not_allowed" for detail in fields.values())
        return {
            **scope, "artifact_id": artifact_id, "media_type": "application/json",
            "representation": "behavior-json/1", "policy_id": self.policy_id,
            "body_text": body, "stored_bytes": len(data),
            "stored_sha256": None if body is None else sha256(data).hexdigest(),
            "redacted": int(redacted), "truncated": int("truncated" in statuses),
            "omitted_reason": fields[""]["reason"] if body is None else None,
        }
