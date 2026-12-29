"""Owned read snapshots, bounded diagnostics and the inspection JSON envelope."""
from collections import OrderedDict
from contextlib import closing
from functools import cache, lru_cache
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import sys
import time

from ._behavior_coverage import utc_instant
from ._behavior_values import CUTOFF_EVENT_KINDS, validate_stored_definition, validate_stored_measurement
from ._logging import emit
from ._storage import read_schema
from ._values import PROJECTION_LIMIT, parse_original_arguments, validate_control


_logger = logging.getLogger(__name__)

FORMAT = "mfr.inspect/1"
DEFAULT_OUTPUT_BYTES = 65_536
MAX_OUTPUT_BYTES = 1_048_576
DISPLAY_BYTES = 512
DIAGNOSTIC_LIMIT = 20
RECORDING_ERROR_CODES = ("incompatible_schema", "recording_unreadable", "recording_open_wal",
                         "incompatible_profile")

_LEGACY_HEADER = (0, 6)
_BEHAVIOR_HEADER = (0x46524248, 7)

TABLE_COLUMNS = {
    "runs": "run_id started_at ended_at environment_json policy_json coverage_json dropped_events writer_errors close_state".split(),
    "artifacts": "artifact_id run_id media_type representation body_text stored_sha256 stored_bytes observed_bytes redacted truncated omitted_reason policy_id".split(),
    "turns": "run_id turn_id conversation_id started_at ended_at prompt_ref dataset_item_id repeat_index conditions_json condition_key host_outcome capture_state coverage_json".split(),
    "events": "event_id run_id turn_id sequence event_version kind boundary provenance source_id observed_at observed_mono_ms model_call_id decision_id operation_id parent_operation_id client_id server_key method name state payload_ref catalog_ref details_json".split(),
    "findings": "finding_id run_id turn_id target_event_id analysis_id checker checker_version config_json config_hash metric result score reason evidence_ids_json created_at".split(),
    "links": "link_id run_id witness_event_id source_event_id target_event_id relation source_slot source_pointer target_slot target_pointer details_json".split(),
    "operations": "run_id operation_id turn_id model_call_id decision_id dispatch_event_id link_basis client_id server_key method name status resolution input_rounds start_event_id end_event_id started_at ended_at duration_ms error_code".split(),
}
VIEW_COLUMNS = {
    "observed_events": TABLE_COLUMNS["events"],
    "request_members": "run_id request_event_id turn_id model_call_id request_sequence manifest_ref message_index message_path message_pointer message_artifact_id artifact_missing omitted_reason redacted truncated".split(),
    "answer_occurrences": "run_id request_event_id turn_id model_call_id request_sequence message_index message_artifact_id link_id source_event_id binding_witness_event_id binding_request_event_id target_pointer details_json association_state".split(),
}


class InspectionError(Exception):
    """One expected public refusal, with safe fixed diagnostic wording."""
    def __init__(self, code, reason, message):
        super().__init__(message)
        self.code, self.reason, self.message = code, reason, message


def invalid(reason, message):
    raise InspectionError("invalid_request", reason, message)


def validate_int(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        invalid("invalid_" + name, name + " must be an integer in its documented range.")


def validate_bool(value, name):
    if type(value) is not bool:
        invalid("invalid_" + name, name + " must be a boolean.")


def validate_id(value, name):
    if type(value) is not str or not value:
        invalid("invalid_" + name, name + " must be a nonempty string.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        invalid("invalid_" + name, name + " must be valid UTF-8 text.")


def validate_timeout(timeout):
    if type(timeout) not in (int, float) or not 0 < timeout <= 30 or not math.isfinite(timeout):
        invalid("invalid_timeout", "timeout must be finite, positive and at most 30 seconds.")
    return float(timeout)


def validate_path(path):
    if not isinstance(path, (str, os.PathLike)):
        invalid("invalid_path", "A local recording file path is required.")
    try:
        value = os.fspath(path)
    except (TypeError, ValueError):
        invalid("invalid_path", "A local recording file path is required.")
    if type(value) is not str or not value or value.startswith("file:") or "\x00" in value:
        invalid("invalid_path", "Use a local file path, not a SQLite URI.")
    try:
        value.encode("utf-8")
        candidate = Path(value)
        try:
            return candidate.resolve(strict=True)
        except FileNotFoundError:
            return candidate.resolve(strict=False)
    except (OSError, RuntimeError, UnicodeEncodeError):
        invalid("invalid_path", "The recording path cannot be resolved.")


def json_value(text):
    try:
        return json.loads(text)
    except (TypeError, ValueError, RecursionError):
        return None


def json_object(text):
    value = json_value(text)
    return value if type(value) is dict else {}


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def envelope(operation, scope, data):
    return {"format": FORMAT, "operation": operation, "ok": True, "scope": scope,
            "data": data, "unknowns": [], "cutoffs": [],
            "diagnostics_omitted": {"unknowns": 0, "cutoffs": 0},
            "error": None, "untrusted_content": True}


def error_envelope(operation, code, reason, message):
    result = envelope(operation, {}, None)
    result.update(ok=False, error={"code": code, "reason": reason, "message": message})
    # Errors never echo arbitrary IDs, SQL, body content or exception reprs.
    if len(encode(result)) > 1024:
        result["error"]["message"] = "The requested inspection could not be completed."
    return result


_CACHE_MAX_BYTES = 8_388_608
_CACHE_MAX_ENTRIES = 4096
_CACHE_ENTRY_BYTES = 1_048_576
_CACHE_ENTRY_OVERHEAD = 256


class _ReadCache:
    """Bound retained immutable facts, not output arrays or total process memory."""
    def __init__(self, check_deadline):
        self.check_deadline = check_deadline
        self.entries = OrderedDict()
        self.bytes = 0
        self.high_water_bytes = self.high_water_entries = 0
        self.max_bytes = _CACHE_MAX_BYTES
        self.max_entries = _CACHE_MAX_ENTRIES
        self.max_entry_bytes = _CACHE_ENTRY_BYTES
        self.minima_disabled = False

    def _size(self, value):
        self.check_deadline()
        size = sys.getsizeof(value)
        if isinstance(value, sqlite3.Row):
            # sqlite3.Row owns a value tuple and column-name metadata. Count
            # them conservatively even if the cursor shares those objects.
            size += self._size(tuple(value)) + self._size(tuple(value.keys()))
        elif isinstance(value, tuple):
            size += sum(self._size(item) for item in value)
        return size

    def lookup(self, key):
        self.check_deadline()
        if key not in self.entries:
            return False, None
        value, _ = self.entries[key]
        self.entries.move_to_end(key)
        return True, value

    def store(self, key, value):
        self.check_deadline()
        cost = self._size(key) + self._size(value) + _CACHE_ENTRY_OVERHEAD
        if cost > min(self.max_bytes, self.max_entry_bytes) or self.max_entries < 1:
            if key[0] == "member_min":
                self.minima_disabled = True
            return
        if key in self.entries:
            _, previous_cost = self.entries.pop(key)
            self.bytes -= previous_cost
        while self.entries and (self.bytes + cost > self.max_bytes or len(self.entries) >= self.max_entries):
            self.check_deadline()
            old_key, (_, old_cost) = self.entries.popitem(last=False)
            self.bytes -= old_cost
            if old_key[0] == "member_min":
                self.minima_disabled = True
        self.entries[key] = (value, cost)
        self.bytes += cost
        self.high_water_bytes = max(self.high_water_bytes, self.bytes)
        self.high_water_entries = max(self.high_water_entries, len(self.entries))

    def get(self, key, load, *, admit=None):
        found, value = self.lookup(key)
        if found:
            return value
        value = load()
        self.check_deadline()
        if admit is None or admit(value):
            self.store(key, value)
        elif key[0] == "member_min":
            self.minima_disabled = True
        return value

    def clear(self):
        self.entries.clear()
        self.bytes = 0


class Context:
    """Own the deadline and diagnostics of one call, never a shared session."""
    def __init__(self, operation, scope, max_output_bytes=DEFAULT_OUTPUT_BYTES, no_content=False, timeout=10.0):
        self.operation = operation
        self.scope = scope
        self.run_id = scope.get("run_id")
        self.max_output_bytes = max_output_bytes
        self.no_content = no_content
        self.deadline = time.monotonic() + timeout
        self.connection = None
        self.journal_mode = None
        self.unknowns = []
        self.cutoffs = []
        self.diagnostics_omitted = {"unknowns": 0, "cutoffs": 0}
        self._cache = _ReadCache(self.check_deadline)
        self._member_through = {}

    def check_deadline(self):
        if time.monotonic() >= self.deadline:
            raise InspectionError("query_timeout", "deadline_expired", "The inspection deadline expired.")

    def _diagnostic(self, kind, code, path, ids, count):
        entries = getattr(self, kind)
        if len(entries) >= DIAGNOSTIC_LIMIT:
            self.diagnostics_omitted[kind] += 1
        else:
            entries.append({"code": code, "path": path, "ids": ids or {}, "count": count})

    def unknown(self, code, path="", ids=None, count=None):
        self._diagnostic("unknowns", code, path, ids, count)

    def cutoff(self, code, path="", ids=None, count=None):
        self._diagnostic("cutoffs", code, path, ids, count)


def display(value, ctx, path, identity=False):
    if type(value) is not str or identity:
        return value
    raw = value.encode("utf-8")
    if len(raw) <= DISPLAY_BYTES:
        return value
    clipped = raw[:DISPLAY_BYTES].decode("utf-8", errors="ignore")
    ctx.cutoff("string_limit", path, count=len(raw) - len(clipped.encode("utf-8")))
    return clipped


def _drop_diagnostic(ctx):
    for kind in ("unknowns", "cutoffs"):
        entries = getattr(ctx, kind)
        for index in range(len(entries) - 1, -1, -1):
            if kind == "cutoffs" and entries[index]["code"] == "byte_limit":
                continue
            entries.pop(index)
            ctx.diagnostics_omitted[kind] += 1
            return True
    return False


def _pointer_exists(data, pointer):
    if not pointer:
        return True
    if not pointer.startswith("/"):
        return False
    value = data
    for token in pointer[1:].split("/"):
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, list) and key.isdigit() and int(key) < len(value):
            value = value[int(key)]
        else:
            return False
    return True


def _prune_diagnostics(ctx, data):
    for kind in ("unknowns", "cutoffs"):
        entries = getattr(ctx, kind)
        retained = [item for item in entries if _pointer_exists(data, item["path"])]
        ctx.diagnostics_omitted[kind] += len(entries) - len(retained)
        entries[:] = retained


def _context_envelope(ctx, data):
    result = envelope(ctx.operation, ctx.scope, data)
    result["unknowns"] = ctx.unknowns
    result["cutoffs"] = ctx.cutoffs
    result["diagnostics_omitted"] = ctx.diagnostics_omitted
    return result


def finish_envelope(ctx, data, shrink=None):
    result = _context_envelope(ctx, data)
    clipped = False
    while True:
        ctx.check_deadline()
        _prune_diagnostics(ctx, data)
        size = len(encode(result))
        ctx.check_deadline()
        if size <= ctx.max_output_bytes:
            return result
        if not clipped:
            ctx.cutoff("byte_limit", "", count=None)
            clipped = True
        if shrink is not None and shrink():
            continue
        if _drop_diagnostic(ctx):
            continue
        raise InspectionError("limit_exceeded", "required_output", "The required intact output cannot fit its byte budget.")


def _verify_legacy_schema(connection):
    names = {row["name"]: row["type"] for row in connection.execute("SELECT name,type FROM sqlite_master WHERE type IN ('table','view')")}
    for expected_type, definitions in (("table", TABLE_COLUMNS), ("view", VIEW_COLUMNS)):
        for name, required in definitions.items():
            if names.get(name) != expected_type:
                raise InspectionError("incompatible_schema", "missing_schema_object", "A required database table or view is unavailable.")
            columns = {row["name"] for row in connection.execute('PRAGMA table_info("' + name + '")')}
            if not set(required) <= columns:
                raise InspectionError("incompatible_schema", "missing_schema_column", "A required database column is unavailable.")


@cache
def _behavior_schema_objects():
    """Read the expected on-disk definitions from a trusted canonical schema."""
    try:
        source = read_schema("schema_behavior.sql")
        with closing(sqlite3.connect(":memory:")) as canonical:
            canonical.executescript(source)
            return {(kind, name): sql for kind, name, sql in canonical.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL"
            )}
    except (OSError, UnicodeError, sqlite3.Error) as error:
        raise InspectionError("incompatible_schema", "profile_schema_unavailable",
                              "The installed behavior recording schema could not be verified.") from error


def _verify_cutoff_outcomes(connection):
    # Endpoint verification has established the timeout status for function cutoffs.
    with closing(connection.execute("""
        SELECT 1
        FROM operations AS operation
        JOIN runs AS run ON run.run_id = operation.run_id
        WHERE operation.status = 'timeout'
          AND NOT CASE operation.native_outcome
              WHEN 'returned' THEN operation.exception_type IS NULL
              WHEN 'exception' THEN 1
              ELSE operation.native_outcome IS NULL AND operation.exception_type IS NULL
                   AND (run.close_state IS 'open' OR run.close_state IS 'incomplete')
          END
        LIMIT 1
        """)) as invalid:
        if invalid.fetchone() is not None:
            raise InspectionError("recording_unreadable", "storage_failure",
                                  "The behavior recording contains an inconsistent native cutoff outcome.")


def _validate_cutoff_witness(witness):
    if witness["operation_id"] is None or witness["start_details"] is None:
        raise ValueError("the cutoff must be the terminal event of its scoped function operation")

    cutoff = parse_original_arguments(witness["cutoff_details"])
    started = parse_original_arguments(witness["start_details"])
    if (not isinstance(cutoff, dict) or cutoff.get("unfinished") is not True or not isinstance(started, dict)
            or cutoff.get("operation_id") != witness["operation_id"]
            or started.get("operation_id") != witness["operation_id"] or started.get("name") != cutoff.get("name")):
        raise ValueError("the cutoff must show unfinished work for its recorded wait")
    validate_control(cutoff.get("name"), "wait name", nonempty=True)
    start_ns, cutoff_ns, elapsed_ns = witness["start_ns"], witness["cutoff_ns"], witness["elapsed_ns"]
    if (type(start_ns) is not int or type(cutoff_ns) is not int or type(elapsed_ns) is not int
            or cutoff_ns < start_ns or elapsed_ns != cutoff_ns - start_ns):
        raise ValueError("the recorded wait must preserve its observed elapsed time")


def _verify_cutoff_endpoints(connection, check_deadline):
    kinds = tuple(CUTOFF_EVENT_KINDS.values())
    error = "The behavior recording contains an inconsistent cutoff endpoint."
    # Start with the events so a misleading operation status cannot hide a cutoff.
    try:
        with closing(connection.execute("""
            SELECT cutoff.details_json AS cutoff_details, cutoff.monotonic_ns AS cutoff_ns,
                   started.details_json AS start_details, started.monotonic_ns AS start_ns,
                   operation.operation_id, operation.elapsed_ns
            FROM events AS cutoff
            LEFT JOIN operations AS operation ON operation.run_id = cutoff.run_id
              AND operation.execution_id = cutoff.execution_id AND operation.end_event_id = cutoff.event_id
              AND json_type(cutoff.details_json, '$.operation_id') IS 'text'
              AND operation.operation_id = json_extract(cutoff.details_json, '$.operation_id')
              AND operation.kind = 'function' AND operation.status = 'timeout'
              AND operation.ended_at = cutoff.observed_at
              AND cutoff.source_id = 'application' AND cutoff.family = 'function'
              AND cutoff.event_version = 1 AND cutoff.component = 'behavior'
              AND cutoff.provenance = 'observed' AND cutoff.witness_class = 'app_reported'
            LEFT JOIN events AS started ON started.run_id = operation.run_id
              AND started.execution_id = operation.execution_id AND started.event_id = operation.start_event_id
              AND started.source_id = cutoff.source_id AND operation.started_at = started.observed_at
              AND started.kind = 'function.start' AND started.family = 'function' AND started.event_version = 1
              AND started.component = cutoff.component AND started.provenance = cutoff.provenance
              AND started.witness_class = cutoff.witness_class
            WHERE cutoff.kind IN (?, ?)
            """, kinds)) as witnesses:
            for witness in witnesses:
                check_deadline()
                _validate_cutoff_witness(witness)
    except (ValueError, RecursionError) as cause:
        check_deadline()
        raise InspectionError("recording_unreadable", "storage_failure", error) from cause

    # An operation can borrow a cutoff even while the cutoff still has its correct owner.
    check_deadline()
    with closing(connection.execute("""
        SELECT 1
        FROM operations AS operation
        LEFT JOIN events AS terminal ON terminal.run_id = operation.run_id
          AND terminal.execution_id = operation.execution_id AND terminal.event_id = operation.end_event_id
        WHERE ((operation.kind = 'function' AND operation.status = 'timeout') OR terminal.kind IN (?, ?))
          AND NOT (operation.kind = 'function' AND operation.status = 'timeout'
                   AND (terminal.kind IS ? OR terminal.kind IS ?)
                   AND json_extract(terminal.details_json, '$.operation_id') IS operation.operation_id)
        LIMIT 1
        """, (*kinds, *kinds))) as invalid:
        if invalid.fetchone() is not None:
            raise InspectionError("recording_unreadable", "storage_failure", error)


def _verify_ordinary_operation_endpoint(details_json, operation_id):
    if details_json is None:
        raise ValueError("the operation requires its scoped native endpoint")
    details = parse_original_arguments(details_json)
    if not isinstance(details, dict) or details.get("operation_id") != operation_id:
        raise ValueError("the endpoint must identify its own operation")


def _verify_ordinary_operations(connection, check_deadline):
    error = "The behavior recording contains inconsistent ordinary operation evidence."
    # Verify the endpoints referenced by each ordinary function operation.
    try:
        check_deadline()
        with closing(connection.execute("""
            SELECT operation.operation_id, operation.kind, operation.status,
                   operation.native_outcome, operation.exception_type,
                   started.details_json AS start_details,
                   terminal.kind AS terminal_kind, terminal.details_json AS terminal_details
            FROM operations AS operation
            LEFT JOIN events AS started ON started.run_id = operation.run_id
              AND started.execution_id = operation.execution_id AND started.event_id = operation.start_event_id
              AND started.kind = 'function.start' AND started.family = 'function'
              AND started.source_id = 'application' AND started.component = 'behavior' AND started.event_version = 1
              AND started.provenance = 'observed' AND started.witness_class = 'app_reported'
            LEFT JOIN events AS terminal ON terminal.run_id = operation.run_id
              AND terminal.execution_id = operation.execution_id AND terminal.event_id = operation.end_event_id
              AND terminal.family = started.family AND terminal.source_id = started.source_id
              AND terminal.component = started.component AND terminal.event_version = started.event_version
              AND terminal.provenance = started.provenance AND terminal.witness_class = started.witness_class
            WHERE operation.status <> 'timeout'
              AND (operation.kind = 'function' OR started.event_id IS NOT NULL)
            """)) as operations:
            for operation in operations:
                check_deadline()
                if operation["kind"] != "function":
                    raise ValueError("the operation must agree with its native function start")
                operation_id = operation["operation_id"]
                _verify_ordinary_operation_endpoint(operation["start_details"], operation_id)
                status, outcome = operation["status"], operation["native_outcome"]
                exception_type = operation["exception_type"]
                if status in ("running", "incomplete"):
                    if outcome is not None or exception_type is not None:
                        raise ValueError("an unsettled operation cannot claim a native outcome")
                    continue
                if (outcome != status or operation["terminal_kind"] != f"function.{status}"
                        or (status == "returned" and exception_type is not None)):
                    raise ValueError("the settled operation requires a matching native outcome")
                _verify_ordinary_operation_endpoint(operation["terminal_details"], operation_id)
    except (ValueError, RecursionError) as cause:
        check_deadline()
        raise InspectionError("recording_unreadable", "storage_failure", error) from cause

    # Match each native event to its owner's exact pointer. Custom events can
    # share these kind names, so require the recorder's native v1 identity.
    check_deadline()
    with closing(connection.execute("""
        SELECT 1
        FROM events AS endpoint
        WHERE endpoint.kind IN ('function.start', 'function.returned', 'function.exception')
          AND endpoint.family = 'function' AND endpoint.source_id = 'application'
          AND endpoint.component = 'behavior' AND endpoint.event_version = 1
          AND endpoint.provenance = 'observed' AND endpoint.witness_class = 'app_reported'
          AND NOT EXISTS (
              SELECT 1 FROM operations AS operation
              WHERE operation.run_id = endpoint.run_id AND operation.execution_id = endpoint.execution_id
                AND operation.kind = 'function'
                AND json_type(endpoint.details_json, '$.operation_id') IS 'text'
                AND operation.operation_id = json_extract(endpoint.details_json, '$.operation_id')
                AND CASE endpoint.kind
                    WHEN 'function.start' THEN operation.start_event_id = endpoint.event_id
                    ELSE operation.end_event_id = endpoint.event_id AND endpoint.kind = ('function.' || operation.status)
                END
          )
        LIMIT 1
        """)) as unowned:
        if unowned.fetchone() is not None:
            raise InspectionError("recording_unreadable", "storage_failure", error)


def _verify_measurement_cutoff(connection, measurement):
    event_id, source_id = measurement["censor_event_id"], measurement["censor_source_id"]
    if (not event_id or event_id != measurement["witness_event_id"] or source_id != "application"
            or source_id != measurement["source_id"] or measurement["grain"] != "execution"):
        raise ValueError("the measurement must reference its scoped cutoff witness")

    with closing(connection.execute(
        "SELECT kind FROM events WHERE run_id = ? AND execution_id = ? AND event_id = ? AND source_id = ?",
        (measurement["run_id"], measurement["execution_id"], event_id, source_id),
    )) as events:
        event = events.fetchone()
    if event is None or event["kind"] not in CUTOFF_EVENT_KINDS.values():
        raise ValueError("a duration bound requires a timeout or deadline witness")


def _verify_behavior_measurements(connection, check_deadline):
    # Reuse definitions within this snapshot without retaining the whole inventory.
    @lru_cache(maxsize=16)
    def definition_contract(definition_id, censored):
        with closing(connection.execute(
            "SELECT * FROM metric_definitions WHERE definition_id = ?", (definition_id,)
        )) as definitions:
            definition = definitions.fetchone()
        if definition is None:
            raise ValueError("measurement definition is unavailable")
        return validate_stored_definition(definition, censored=censored)

    try:
        check_deadline()
        # Definitions can arrive before their first measurement. Stream the
        # inventory separately so those rows receive the same semantic checks.
        with closing(connection.execute("SELECT * FROM metric_definitions")) as definitions:
            for definition in definitions:
                check_deadline()
                validate_stored_definition(definition, censored=False)
        with closing(connection.execute("SELECT * FROM measurements")) as measurements:
            for row in measurements:
                check_deadline()
                censored = row["status"] == "censored"
                scale, source_id = definition_contract(row["definition_id"], censored)
                validate_stored_measurement(row, scale, source_id=source_id)
                if censored:
                    _verify_measurement_cutoff(connection, row)
    except (ValueError, RecursionError) as error:
        check_deadline()
        raise InspectionError("recording_unreadable", "storage_failure",
                              "The behavior recording contains an invalid measurement or metric definition.") from error


def _verify_native_fact_witnesses(connection, check_deadline):
    # Censored measurements use cutoff witnesses. Group the ordinary facts by
    # witness so the reverse check does not repeatedly scan facts in an execution.
    check_deadline()
    with closing(connection.execute("""
        WITH facts(run_id, execution_id, event_id, family, kind, provenance, has_declared_origin) AS (
            SELECT run_id, execution_id, event_id, 'check', 'check.recorded', 'declared', 1
            FROM checks
            UNION ALL
            SELECT run_id, execution_id, witness_event_id, 'measurement', 'measurement.recorded',
                   'observed', origin IS 'declared'
            FROM measurements
            WHERE source_id = 'application' AND status <> 'censored'
        ), owners AS (
            SELECT run_id, execution_id, event_id, family, kind, COUNT(*) AS fact_count
            FROM facts
            GROUP BY run_id, execution_id, event_id, family, kind
        )
        SELECT 1
        FROM facts AS fact
        WHERE NOT fact.has_declared_origin OR NOT EXISTS (
            SELECT 1
            FROM events AS witness
            WHERE witness.run_id = fact.run_id AND witness.execution_id = fact.execution_id
              AND witness.event_id = fact.event_id AND witness.family = fact.family AND witness.kind = fact.kind
              AND witness.source_id = 'application' AND witness.component = 'behavior' AND witness.event_version = 1
              AND witness.provenance = fact.provenance AND witness.witness_class = 'app_reported'
        )
        UNION ALL
        SELECT 1
        FROM events AS witness
        LEFT JOIN owners AS owner ON owner.run_id = witness.run_id AND owner.execution_id = witness.execution_id
          AND owner.event_id = witness.event_id AND owner.family = witness.family AND owner.kind = witness.kind
        WHERE witness.source_id = 'application'
          AND ((witness.family = 'check' AND witness.kind = 'check.recorded')
               OR (witness.family = 'measurement' AND witness.kind = 'measurement.recorded'))
          AND owner.fact_count IS NOT 1
        LIMIT 1
        """)) as invalid:
        if invalid.fetchone() is not None:
            raise InspectionError("recording_unreadable", "storage_failure",
                                  "The behavior recording contains inconsistent native fact witnesses.")


def _stored_coverage_slots(encoded):
    slots = parse_original_arguments(encoded)
    if type(slots) is not list or any(type(slot) is not str or not slot for slot in slots):
        raise ValueError("coverage inputs must be slot identifiers")
    unique = set(slots)
    if len(unique) != len(slots):
        raise ValueError("coverage inputs must be distinct")
    return unique


def _verify_complete_coverage_claim(connection, row, check_deadline):
    if row["reason"] is not None:
        raise ValueError("complete coverage cannot retain an incomplete reason")
    validate_control(row["terminal_barrier"], "terminal barrier", nonempty=True)
    available = _stored_coverage_slots(row["available_inputs_json"])
    sampling = parse_original_arguments(row["sampling_json"])
    if (row["loss_count"] != 0 or type(sampling) is not dict or sampling.get("sampled", False) is not False
            or _stored_coverage_slots(row["expected_inputs_json"]) != available):
        raise ValueError("complete coverage requires every expected input without loss or sampling")
    start, end = utc_instant(row["window_start"]), utc_instant(row["window_end"])
    if start >= end:
        raise ValueError("coverage requires a nonempty observation window")

    scope = tuple(row[name] for name in ("run_id", "execution_id", "source_id", "family", "coverage_id"))
    receipts = (
        "FROM events WHERE run_id=? AND execution_id=? AND source_id=? AND family=? "
        "AND provenance='observed' AND witness_class='boundary_adapter' "
        "AND json_extract(details_json, '$.coverage.coverage_id')=?"
    )
    with closing(connection.execute(
        f"SELECT event_id,observed_at,monotonic_ns,details_json {receipts} "
        "AND json_type(details_json, '$.coverage.input_id') IS 'null' LIMIT 2", scope,
    )) as terminal_receipts:
        terminal = terminal_receipts.fetchone()
        if terminal is None or terminal["event_id"] != row["completion_event_id"] or terminal_receipts.fetchone():
            raise ValueError("complete coverage requires one scoped boundary terminal receipt")
    terminal_detail = parse_original_arguments(terminal["details_json"])["coverage"]
    terminal_loss = terminal_detail.get("loss_count")
    terminal_ns = terminal["monotonic_ns"]
    if (terminal_ns is None or utc_instant(terminal["observed_at"]) < end
            or type(terminal_loss) is not int or terminal_loss != 0 or terminal_detail.get("sampled") is not False):
        raise ValueError("the terminal receipt does not substantiate complete coverage")

    with closing(connection.execute(
        f"SELECT json_extract(details_json, '$.coverage.input_id'),observed_at,monotonic_ns {receipts} "
        "AND json_type(details_json, '$.coverage.input_id') IS 'text'", scope,
    )) as inputs:
        for slot, observed_at, observed_ns in inputs:
            check_deadline()
            if observed_ns is None or observed_ns >= terminal_ns or not start <= utc_instant(observed_at) < end:
                raise ValueError("complete coverage contains a late input receipt")
            if slot not in available:
                raise ValueError("complete coverage contains an unexpected or duplicate input receipt")
            available.remove(slot)
    if available:
        raise ValueError("complete coverage contains an unwitnessed available input")


def _verify_behavior_coverage(connection, check_deadline):
    try:
        check_deadline()
        with closing(connection.execute("SELECT * FROM coverage WHERE status='complete'")) as rows:
            for row in rows:
                check_deadline()
                _verify_complete_coverage_claim(connection, row, check_deadline)
    except (ValueError, RecursionError) as error:
        check_deadline()
        raise InspectionError("recording_unreadable", "storage_failure",
                              "The behavior recording contains a contradictory complete coverage claim.") from error


def _verify_behavior_schema(connection, check_deadline):
    expected = _behavior_schema_objects()
    names = tuple(name for _, name in expected)
    parameters = ",".join("?" for _ in names)
    observed = {(kind, name): sql for kind, name, sql in connection.execute(
        "SELECT type,name,sql FROM sqlite_master WHERE name IN (" + parameters + ")", names
    )}
    if not expected.keys() <= observed.keys():
        raise InspectionError("incompatible_schema", "missing_schema_object",
                              "A required behavior recording schema object is unavailable.")
    if any(observed[key] != definition for key, definition in expected.items()):
        raise InspectionError("incompatible_schema", "schema_definition",
                              "The behavior recording has an incompatible schema definition.")
    if connection.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
        raise InspectionError("recording_unreadable", "storage_failure",
                              "The behavior recording is not an intact SQLite file.")
    # Quick check omits foreign keys. Validate them in the same read snapshot.
    with closing(connection.execute("PRAGMA main.foreign_key_check")) as violations:
        if violations.fetchone() is not None:
            raise InspectionError("recording_unreadable", "storage_failure",
                                  "The behavior recording contains broken references.")
    check_deadline()
    previous_limit = connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, PROJECTION_LIMIT)
    try:
        _verify_cutoff_endpoints(connection, check_deadline)
        _verify_cutoff_outcomes(connection)
        _verify_ordinary_operations(connection, check_deadline)
        _verify_behavior_measurements(connection, check_deadline)
        _verify_native_fact_witnesses(connection, check_deadline)
        _verify_behavior_coverage(connection, check_deadline)
    finally:
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, previous_limit)


def _verify_profile(connection, check_deadline):
    application_id = connection.execute("PRAGMA application_id").fetchone()[0]
    user_version = connection.execute("PRAGMA user_version").fetchone()[0]
    header = application_id, user_version
    if header == _LEGACY_HEADER:
        _verify_legacy_schema(connection)
        return "legacy"
    if header == _BEHAVIOR_HEADER:
        _verify_behavior_schema(connection, check_deadline)
        return "behavior"
    if application_id == _LEGACY_HEADER[0]:
        raise InspectionError("incompatible_schema", "schema_version",
                              "This reader requires database schema version 6.")
    if application_id == _BEHAVIOR_HEADER[0]:
        raise InspectionError("incompatible_schema", "schema_version",
                              "The behavior recording application ID requires database schema version 7.")
    raise InspectionError("incompatible_schema", "schema_application_id",
                          "This file has an unsupported recording application ID.")


def require_legacy_profile(profile):
    if profile == "behavior":
        raise InspectionError("incompatible_profile", "behavior_recording",
                              "This is a behavior recording. Supply a legacy recording with schema version 6.")


def verify_schema(connection, check_deadline):
    require_legacy_profile(_verify_profile(connection, check_deadline))


def _connect_read(ctx, path):
    ctx.check_deadline()
    remaining = max(0, ctx.deadline - time.monotonic())
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=min(1.0, remaining))
    ctx.connection = connection
    connection.row_factory = sqlite3.Row
    connection.set_progress_handler(lambda: int(time.monotonic() >= ctx.deadline), 1000)
    connection.execute("PRAGMA query_only=ON")
    connection.execute("BEGIN")
    ctx.journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    return connection


def open_read(ctx, path):
    connection = _connect_read(ctx, path)
    verify_schema(connection, ctx.check_deadline)
    ctx.check_deadline()


def storage_error(ctx, error):
    if ctx is not None:
        try:
            ctx.check_deadline()
        except InspectionError as expired:
            return expired
        name = getattr(error, "sqlite_errorname", "")
        if ctx.journal_mode == "wal" and name in {"SQLITE_READONLY_CANTINIT", "SQLITE_READONLY_RECOVERY", "SQLITE_CANTOPEN_DIRTYWAL"}:
            return InspectionError("recording_open_wal", "wal_read_failure", "The WAL recording needs its accessible original or complete stopped fileset.")
    return InspectionError("recording_unreadable", "storage_failure", "The recording could not be read.")


def recording_profile(path, *, timeout=10.0):
    """Verify the profile without executing an inspection or returning recorded rows."""
    ctx = Context("recording_profile", {}, timeout=validate_timeout(timeout))
    try:
        connection = _connect_read(ctx, validate_path(path))
        profile = _verify_profile(connection, ctx.check_deadline)
        ctx.check_deadline()
        return profile
    except sqlite3.Error as error:
        raise storage_error(ctx, error) from error
    finally:
        if ctx.connection is not None:
            ctx.connection.close()


def resolve_latest_run(connection):
    row = connection.execute(
        "SELECT run_id FROM runs ORDER BY started_at DESC, rowid DESC LIMIT 1"
    ).fetchone()
    if row is None:
        raise InspectionError("invalid_request", "no_runs", "The recording contains no recorded runs.")
    return row["run_id"]


def run_read(operation, path, scope, work, *, max_output_bytes,
             no_content, timeout=10.0, validate=None, content=False):
    ctx = None
    try:
        validate_int(max_output_bytes, 1024, MAX_OUTPUT_BYTES, "max_output_bytes")
        validate_bool(no_content, "no_content")
        timeout = validate_timeout(timeout)
        resolved = validate_path(path)
        for name, value in scope.items():
            if name == "run_id" and value is None:
                continue
            validate_id(value, name)
        if validate is not None:
            validate()
        if content and no_content:
            raise InspectionError("content_disabled", "no_content", "Explicit content access is disabled by this output policy.")
        ctx = Context(operation, dict(scope), max_output_bytes, no_content, timeout)
        ctx.path = resolved
        open_read(ctx, resolved)
        if "run_id" in scope and ctx.run_id is None:
            ctx.run_id = ctx.scope["run_id"] = resolve_latest_run(ctx.connection)
        elif ctx.run_id is not None and ctx.connection.execute("SELECT 1 FROM runs WHERE run_id=?", (ctx.run_id,)).fetchone() is None:
            raise InspectionError("unknown_run", "unknown_run", "The selected run is unavailable in this recording.")
        value = work(ctx)
        data, shrink = value if isinstance(value, tuple) else (value, None)
        result = finish_envelope(ctx, data, shrink)
    except InspectionError as error:
        result = error_envelope(operation, error.code, error.reason, error.message)
    except sqlite3.Error as error:
        translated = storage_error(ctx, error)
        result = error_envelope(operation, translated.code, translated.reason, translated.message)
    finally:
        if ctx is not None:
            ctx._cache.clear()
            ctx._member_through.clear()
        if ctx is not None and ctx.connection is not None:
            ctx.connection.set_authorizer(None)
            ctx.connection.set_progress_handler(None, 0)
            try:
                ctx.connection.rollback()
            finally:
                ctx.connection.close()
    # Host handlers run only after this call releases its read transaction.
    if result["ok"]:
        emit(_logger, logging.DEBUG, "inspection_completed operation=%s", operation)
    else:
        error = result["error"]
        level = logging.WARNING if error["code"] in (*RECORDING_ERROR_CODES, "query_timeout") else logging.DEBUG
        emit(_logger, level, "inspection_failed operation=%s code=%s reason=%s",
             operation, error["code"], error["reason"])
    return result
