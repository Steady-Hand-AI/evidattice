"""Local pytest inventory, controller manifests, and portable source receipts."""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile
from uuid import uuid4

from ._behavior_retention import BehaviorRetention

_SCHEMA = 1
_MAX_JSON = 16 * 1024 * 1024
_START = "pytest-start"
_FINAL = "pytest-final"
_RECEIPT = "pytest-source-receipt"
_COMPANION = "pytest-companion"
_SOURCE_BINDING = "pytest.source.bound"
_MCP_TURN_BINDING = "pytest.mcp.turn.bound"
_MCP_TURN_FIELDS = {"slot", "profile", "path", "size", "sha256", "run_id", "turn_id"}
_RETENTION = BehaviorRetention()
_SLOT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/-]{0,159}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MCP_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}")
_ERROR = (OSError, ValueError, sqlite3.Error)
_ATTEMPT_SOURCE = {"slot": "attempt", "profile": "pytest", "observations": []}
_EXCEPTIONS = {"skipped", "deselected"}
_FINISHED_ATTEMPTS = {"finished", "completed", "rerun"}
_CASE_PHASES = {"setup", "call"}
_PHASES = {*_CASE_PHASES, "teardown"}
_OUTCOMES = {"passed", "failed", "skipped"}


def _json_bytes(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
            + "\n").encode("ascii")


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate object member in pytest evidence")
    return result


def _read_json(path):
    with Path(path).open("rb") as stream:
        data = stream.read(_MAX_JSON + 1)
    if len(data) > _MAX_JSON:
        raise ValueError("pytest evidence exceeds its JSON size limit")
    value = json.loads(data, object_pairs_hook=_unique_object)
    if type(value) is not dict:
        raise ValueError("pytest evidence must be a JSON object")
    return value, sha256(data).hexdigest()


def atomic_json(path, value):
    """Publish one new JSON file atomically, without replacing a prior artifact."""
    path = Path(path)
    data = _json_bytes(value)
    if len(data) > _MAX_JSON:
        raise ValueError("pytest evidence exceeds its JSON size limit")
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return sha256(data).hexdigest()


def _text(value):
    return _RETENTION.control(value, "pytest evidence identifier", nonempty=True)


def _label(value):
    if type(value) is not str or _SLOT.fullmatch(value) is None:
        raise ValueError("pytest evidence requires a safe label")
    return _text(value)


def _skip_condition(value) -> str | None:
    try:
        return _label(value)
    except ValueError:
        return None


def _skip_condition_kind(phase: str, condition: str) -> str:
    return f"pytest.skip.condition.{phase}.{condition}"


def _object(value, fields, required):
    if type(value) is not dict or not required <= value.keys() <= fields:
        raise ValueError("invalid pytest inventory object")
    return value


def _array(value):
    if type(value) is not list:
        raise ValueError("pytest inventory field must be an array")
    return value


def _identity(value):
    variant = value.get("variant", {})
    if type(variant) is not dict:
        raise ValueError("pytest variant must map axis names to approved labels")
    variant = {_label(key): _label(label) for key, label in variant.items()}
    if _RETENTION.conditions(variant) != variant:
        raise ValueError("pytest variant contains unavailable labels")
    return {"scenario": _text(value.get("scenario")), "version": _text(value.get("version", "1")),
            "variant": variant}


def _identity_key(value):
    return value["scenario"], value["version"], tuple(sorted(value.get("variant", {}).items()))


def _source_key(value):
    return _label(value.get("slot")), _label(value.get("profile"))


def _observation(value):
    _object(value, {"source_id", "kind"}, {"source_id", "kind"})
    return {"source_id": _text(value["source_id"]), "kind": _text(value["kind"])}


def _required_source(value):
    _object(value, {"slot", "profile", "observations"}, {"slot", "profile"})
    slot, profile = _source_key(value)
    observations = [_observation(item) for item in _array(value.get("observations", []))]
    return {"slot": slot, "profile": profile, "observations": observations}


def _na_rules(value):
    blanket = set()
    conditions = set()
    for rule in _array(value):
        if type(rule) is str and rule in _EXCEPTIONS:
            blanket.add(rule)
        elif type(rule) is dict:
            _object(rule, {"outcome", "condition"}, {"outcome", "condition"})
            if rule["outcome"] != "skipped":
                raise ValueError("only pytest skips support condition-specific exceptions")
            conditions.add(_label(rule["condition"]))
        else:
            raise ValueError("unsupported pytest exception")
    return [*sorted(blanket), *({"outcome": "skipped", "condition": value} for value in sorted(conditions))]


def _norm_inventory(value):
    _object(value, {"schema", "required", "late_sources"}, {"schema", "required"})
    if type(value["schema"]) is not int or value["schema"] != _SCHEMA:
        raise ValueError("unsupported pytest inventory schema")
    requirements = []
    identities = set()
    for entry in _array(value["required"]):
        _object(entry, {"scenario", "version", "variant", "min_attempts", "sources", "allow_na", "mcp_slots"},
                {"scenario"})
        identity = _identity(entry)
        key = _identity_key(identity)
        if key in identities:
            raise ValueError("duplicate required pytest execution identity")
        identities.add(key)
        minimum = entry.get("min_attempts", 1)
        if type(minimum) is not int or minimum < 1:
            raise ValueError("minimum pytest attempts must be a positive integer")
        sources = [_required_source(item) for item in _array(entry.get("sources", [_ATTEMPT_SOURCE]))]
        if len({_source_key(item) for item in sources}) != len(sources):
            raise ValueError("duplicate required source slot")
        required = {**identity, "min_attempts": minimum, "sources": sources,
                    "allow_na": _na_rules(entry.get("allow_na", []))}
        mcp_slots = [_label(slot) for slot in _array(entry.get("mcp_slots", []))]
        if "attempt" in mcp_slots or len(set(mcp_slots)) != len(mcp_slots):
            raise ValueError("MCP companions require distinct concrete source slots")
        if mcp_slots:
            required["mcp_slots"] = sorted(mcp_slots)
        requirements.append(required)

    late = []
    for value in _array(value.get("late_sources", [])):
        _object(value, {"slot", "profile"}, {"slot", "profile"})
        slot, profile = _source_key(value)
        if slot == "attempt" or {"slot": slot, "profile": profile} in late:
            raise ValueError("late receipts require distinct concrete pytest source slots")
        late.append({"slot": slot, "profile": profile})
    return {"schema": _SCHEMA, "required": requirements, "late_sources": late}


def _file_name(value):
    name = _text(value)
    if name in {".", ".."} or any(c in name for c in "/\\") or not name.isprintable():
        raise ValueError("pytest source files must be siblings of the manifest or receipt")
    return name


def _file_fingerprint(path):
    size = 0
    digest = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(256 * 1024), b""):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


@contextmanager
def _source_reader(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("pytest recording file is not available")
    if any(path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("pytest recording is not standalone")
    uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as reader:
        yield reader


def _closed_run(reader):
    if (reader.execute("PRAGMA application_id").fetchone(), reader.execute("PRAGMA user_version").fetchone()) != (
        (0x46524248,), (7,),
    ):
        raise ValueError("unsupported pytest recording profile")
    if reader.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("damaged pytest recording")
    if reader.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("invalid pytest recording relationships")
    rows = reader.execute("SELECT run_id, close_state, ended_at FROM runs").fetchall()
    if len(rows) != 1 or rows[0][1] != "clean" or rows[0][2] is None:
        raise ValueError("pytest recording has no clean finalized run")
    return _text(rows[0][0])


def snapshot_source(path, *, slot, profile="pytest", run_id=None, execution_id=None):
    """Describe a clean, portable behavior source without altering its bytes."""
    path = Path(path)
    key = _source_key({"slot": slot, "profile": profile})
    name = _file_name(path.name)
    with _source_reader(path) as reader:
        size, digest = _file_fingerprint(path)
        recorded_run = _closed_run(reader)
        if execution_id is not None and reader.execute(
            "SELECT 1 FROM scenario_executions WHERE run_id=? AND execution_id=? AND ended_at IS NOT NULL",
            (recorded_run, _text(execution_id)),
        ).fetchone() is None:
            raise ValueError("pytest recording has no matching closed execution")
    if run_id is not None and recorded_run != run_id:
        raise ValueError("pytest recording run ID does not match")
    if _file_fingerprint(path) != (size, digest):
        raise ValueError("pytest recording changed during readback")
    source = {"slot": key[0], "profile": key[1], "path": name, "size": size,
              "sha256": digest, "run_id": recorded_run}
    if execution_id is not None:
        source["execution_id"] = execution_id
    return source


def _mcp_file_name(value):
    name = _file_name(value)
    if _MCP_FILE_NAME.fullmatch(name) is None:
        raise ValueError("MCP companions require a neutral portable filename")
    return name


def snapshot_mcp_turn(path, *, slot, run_id, turn_id):
    """Describe an exact turn in a finalized schema 6 recording read-only."""
    from ._inspect_common import InspectionError, verify_schema

    path = Path(path)
    name = _mcp_file_name(path.name)
    slot, run_id, turn_id = _label(slot), _text(run_id), _text(turn_id)
    if slot == "attempt":
        raise ValueError("MCP companions require a concrete source slot")
    with _source_reader(path) as reader:
        size, digest = _file_fingerprint(path)
        reader.row_factory = sqlite3.Row
        try:
            verify_schema(reader, lambda: None)
        except InspectionError as error:
            raise ValueError("unsupported MCP recording profile") from error
        reader.row_factory = None
        if reader.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("damaged MCP recording")
        if reader.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("invalid MCP recording relationships")
        runs = reader.execute("SELECT run_id, close_state, ended_at FROM runs").fetchall()
        if len(runs) != 1 or runs[0][:2] != (run_id, "clean") or runs[0][2] is None:
            raise ValueError("MCP recording has no matching clean finalized run")
        turns = reader.execute(
            "SELECT 1 FROM turns WHERE run_id=? AND turn_id=? AND ended_at IS NOT NULL AND capture_state='complete'",
            (run_id, turn_id),
        ).fetchall()
        if turns != [(1,)]:
            raise ValueError("MCP recording has no matching finalized turn")
    if _file_fingerprint(path) != (size, digest):
        raise ValueError("MCP recording changed during readback")
    return {"slot": slot, "profile": "mcp", "path": name, "size": size,
            "sha256": digest, "run_id": run_id, "turn_id": turn_id}


def _mcp_turn_descriptor(value):
    source = _object(value, _MCP_TURN_FIELDS, _MCP_TURN_FIELDS)
    slot, profile = _source_key(source)
    if profile != "mcp" or slot == "attempt":
        raise ValueError("unsupported MCP companion source")
    name, size, digest, run_id, _ = _reference(source)
    return {"slot": slot, "profile": profile, "path": _mcp_file_name(name), "size": size,
            "sha256": digest, "run_id": run_id, "turn_id": _text(source["turn_id"])}


def _source_binding_id(source, execution_id):
    identity = [source[key] for key in ("slot", "profile", "sha256", "size", "run_id")]
    return sha256(_json_bytes([*identity, execution_id])).hexdigest()


def _mcp_owner_binding_id(source, *, suite_run_id, logical_slot, attempt_id):
    turn = _source_binding_id(source, source["turn_id"])
    owner = sha256(_json_bytes([
        "pytest-mcp-owner-v2", turn, source["path"], _text(suite_run_id), _label(logical_slot), _text(attempt_id),
    ])).hexdigest()
    return f"{turn}:{owner}"


def _slot_from_process(process):
    slot = process.get("source_slot")
    profile = process.get("profile", "pytest")
    return (slot, profile) if type(slot) is str and type(profile) is str else None


def _expected_sources(inventory, expected_workers, workers, attempts, sources):
    expected = {_source_key(item) for item in inventory["late_sources"]}
    expected.update(_source_key(source) for entry in inventory["required"] for source in entry["sources"]
                    if source["slot"] != "attempt")
    expected.update(key for item in (*expected_workers, *workers, *attempts)
                    if (key := _slot_from_process(item)) is not None)
    expected.update(_source_key(source) for source in sources)
    return expected


def _receipt_sources(paths, manifest_id, allowed, issues):
    for path in map(Path, paths):
        try:
            value, _ = _read_json(path)
            if (value.get("kind") != _RECEIPT or value.get("manifest_id") != manifest_id
                    or type(value.get("schema")) is not int or value["schema"] != _SCHEMA):
                raise ValueError("receipt belongs to another pytest run")
            for source in _array(value.get("sources")):
                if _source_key(source) in allowed:
                    yield source, path.parent, True
                else:
                    issues.add("undeclared_late_source")
        except (OSError, ValueError, AttributeError):
            issues.add("invalid_late_receipt")


def _reference(source):
    name = _file_name(source.get("path"))
    size, digest = source.get("size"), source.get("sha256")
    if (type(size) is not int or size < 1 or type(digest) is not str or _SHA256.fullmatch(digest) is None):
        raise ValueError("invalid pytest recording receipt fingerprint")
    execution = _text(source["execution_id"]) if "execution_id" in source else None
    return name, size, digest, _text(source.get("run_id")), execution


def _source_status(expected, candidates):
    records = {}
    paths = {}
    for slot, profile in sorted(expected):
        key = slot, profile
        entry = {"slot": slot, "profile": profile, "status": "missing"}
        records[key] = entry
        fingerprints = set()
        usable = []
        for raw, parent, late in candidates[key]:
            if raw.get("path") is None and all(name not in raw for name in ("size", "sha256", "run_id")):
                continue
            try:
                name, size, digest, run_id, execution = _reference(raw)
            except ValueError:
                entry["status"] = "invalid"
                continue
            fingerprints.add((size, digest, run_id))
            path = parent / name
            if not path.exists():
                continue
            try:
                actual = snapshot_source(path, slot=slot, profile=profile, run_id=run_id, execution_id=execution)
                if actual["sha256"] != digest or actual["size"] != size:
                    raise ValueError("pytest recording fingerprint does not match")
                usable.append((actual, path, late))
            except _ERROR:
                entry["status"] = "damaged"
        if len(fingerprints) > 1:
            entry["status"] = "conflicting"
        elif usable and entry["status"] == "missing":
            descriptor, path, late = min(usable, key=lambda candidate: candidate[2])
            entry.update({key: value for key, value in descriptor.items() if key != "execution_id"},
                         status="available", delivery="late" if late else "final")
            executions = sorted({actual["execution_id"] for actual, _, _ in usable if "execution_id" in actual})
            if executions:
                entry["execution_ids"] = executions
            paths[key] = path

    locations = defaultdict(list)
    for key in paths:
        locations[records[key]["run_id"]].append(key)
    for keys in locations.values():
        if len(keys) > 1:
            for key in keys:
                records[key]["status"] = "conflicting"
                del paths[key]
    return records, paths


def _collection_key(entry):
    if entry.get("local"):
        return None
    try:
        return _identity_key(_identity(entry))
    except ValueError:
        return None


def _native_outcomes(attempt):
    reports = attempt.get("reports", [])
    return [(entry.get("phase"), entry.get("initial_outcome", entry.get("outcome"))) for entry in reports]


def _skipped_before_teardown(reports):
    skipped = False
    for report in reports:
        phase = report.get("phase")
        if phase not in _CASE_PHASES:
            continue
        outcomes = (report.get("initial_outcome"), report.get("outcome"))
        if "failed" in outcomes or (phase == "call" and "passed" in outcomes):
            return False
        skipped |= report.get("outcome") == "skipped"
    return skipped


def _complete_trace(attempt):
    state = attempt.get("state")
    if state not in _FINISHED_ATTEMPTS and state != "skipped":
        return False
    reports = attempt.get("reports", [])
    native = dict(_native_outcomes(attempt))
    emitted = {entry.get("phase"): entry.get("outcome") for entry in reports}
    # Older manifests used "skipped" for a call that completed before a teardown skip.
    if state == "skipped" and (
        emitted.get("teardown") != "skipped" or _skipped_before_teardown(reports)
    ):
        return False
    if len(native) != len(reports) or native.get("setup") not in {"passed", "failed"}:
        return False
    if state == "rerun":
        return any(emitted.get(phase) == "rerun" and native.get(phase) == "failed" for phase in _PHASES)
    if emitted.get("setup") not in _OUTCOMES or emitted.get("teardown") not in _OUTCOMES:
        return False
    return native["setup"] == "failed" or emitted.get("call") in _OUTCOMES


def _valid_recording_scope(path, source, requirement, attempt, observations):
    execution = attempt.get("execution_id")
    if execution is None:
        return False
    with _source_reader(path) as reader:
        row = reader.execute(
            "SELECT conditions_json FROM scenario_executions WHERE run_id=? AND execution_id=? "
            "AND scenario_id=? AND scenario_version=? AND ended_at IS NOT NULL",
            (source["run_id"], execution, requirement["scenario"], requirement["version"]),
        ).fetchone()
        if row is None:
            return False
        conditions = json.loads(row[0])
        if (type(conditions) is not dict or conditions.get("parameters", {}) != requirement["variant"]
                or conditions.get("local_version") or conditions.get("parameter_mapping") == "unmapped"):
            return False
        needed = {(item["source_id"], item["kind"]) for item in observations}
        needed.update(("pytest", f"pytest.{phase}.{outcome}")
                      for phase, outcome in _native_outcomes(attempt)
                      if phase in _PHASES and outcome in _OUTCOMES)
        needed.update(("pytest", f"pytest.{report['phase']}.rerun")
                      for report in attempt.get("reports", [])
                      if report.get("phase") in _PHASES and report.get("outcome") == "rerun")
        return needed <= _recorded_events(reader, source["run_id"], execution)


def _recorded_events(reader, run_id, execution_id):
    return set(reader.execute(
        "SELECT source_id, kind FROM events WHERE run_id=? AND execution_id=?",
        (run_id, execution_id),
    ))


def _binding_owners(attempts, records, paths, *, kind=_SOURCE_BINDING):
    owners = defaultdict(set)
    for key in {_slot_from_process(attempt) for attempt in attempts} & paths.keys():
        run_id = records[key]["run_id"]
        try:
            with _source_reader(paths[key]) as reader:
                for binding, execution in reader.execute(
                    "SELECT source_event_id, execution_id FROM events WHERE run_id=? AND source_id='pytest' "
                    "AND family='lifecycle' AND kind=? AND provenance='declared' AND witness_class='test_reported'",
                    (run_id, kind),
                ):
                    owners[binding].add((run_id, execution))
        except _ERROR:
            # The corresponding native attempt still requires a readable source.
            continue
    return owners


def _side_scope_status(path, source, owner, observations, bindings):
    wanted = {(item["source_id"], item["kind"]) for item in observations}
    status = "unfulfilled"
    for execution in source.get("execution_ids", ()):
        witnesses = bindings.get(_source_binding_id(source, execution), set())
        if owner not in witnesses:
            continue
        if len(witnesses) != 1:
            status = "conflicting"
            continue
        with _source_reader(path) as reader:
            if wanted <= _recorded_events(reader, source["run_id"], execution):
                return "available"
    return status


def _requirement_row(requirement, state):
    row = {name: requirement[name] for name in ("scenario", "version", "variant", "min_attempts")}
    row.update(status="unknown", attempts=[], sources=[], reasons=[])
    if state:
        row["reasons"].append(state)
    return row


def _mcp_source_status(sources, directory, observations):
    wanted = {(item["source_id"], item["kind"]) for item in observations}
    status = "missing"
    for source in sources:
        path = directory / source["path"]
        try:
            actual = set()
            with _source_reader(path) as reader:
                if wanted:
                    actual = set(reader.execute(
                        "SELECT source_id, kind FROM observed_events WHERE run_id=? AND turn_id=?",
                        (source["run_id"], source["turn_id"]),
                    ))
            if _file_fingerprint(path) != (source["size"], source["sha256"]):
                raise ValueError("MCP recording changed during observation readback")
        except _ERROR:
            status = "damaged"
            continue
        if wanted <= actual:
            return "available"
        status = "unfulfilled"
    return status


def _observe_attempt(required, attempt, records, paths, row, bindings, mcp_turns, directory):
    candidate = _slot_from_process(attempt)
    checks = [(candidate, [], True)]
    for source in required["sources"]:
        slot, profile = _source_key(source)
        key = (candidate[0], profile) if candidate and slot == "attempt" and profile != "mcp" else (slot, profile)
        checks.append((key, source["observations"], key == candidate))
    valid = True
    for key, wanted, native in checks:
        status = records.get(key, {}).get("status", "missing")
        if key is not None and key[1] == "mcp":
            turns = mcp_turns.get((attempt["id"], attempt["execution_id"], key[0]), ())
            status = _mcp_source_status(turns, directory, wanted)
        elif key in paths:
            try:
                if native:
                    if not _valid_recording_scope(paths[key], records[key], required, attempt, wanted):
                        status = "unfulfilled"
                elif candidate in paths:
                    owner = (records[candidate]["run_id"], attempt.get("execution_id"))
                    status = _side_scope_status(paths[key], records[key], owner, wanted, bindings)
                else:
                    status = "unfulfilled"
            except _ERROR:
                status = "damaged"
        if status != "available":
            slot, profile = key or ("attempt", "pytest")
            item = {"slot": slot, "profile": profile, "status": status}
            if item not in row["sources"]:
                row["sources"].append(item)
            valid = False
    return valid


def _verified_condition_skip(required, attempt, conditions, records, paths, workers):
    worker = workers.get((attempt.get("worker"), attempt.get("generation")))
    candidate = _slot_from_process(attempt)
    if (worker is None or worker.get("state") != "finished" or candidate not in paths
            or _slot_from_process(worker) != candidate):
        return False

    expected = set()
    for report in attempt.get("reports", []):
        phase = report.get("phase")
        if phase not in _CASE_PHASES or "skipped" not in (report.get("outcome"), report.get("initial_outcome")):
            continue
        condition = _skip_condition(report.get("skip_condition"))
        if (report.get("outcome") != "skipped" or report.get("initial_outcome") != "skipped"
                or condition not in conditions):
            return False
        expected.add(_skip_condition_kind(phase, condition))
    if not expected:
        return False

    path, source = paths[candidate], records[candidate]
    try:
        if not _valid_recording_scope(path, source, required, attempt, ()):
            return False
        with _source_reader(path) as reader:
            actual = {kind for (kind,) in reader.execute(
                "SELECT kind FROM events WHERE run_id=? AND execution_id=? AND source_id='pytest' "
                "AND family='lifecycle' AND component='pytest' AND witness_class='test_reported'",
                (source["run_id"], attempt["execution_id"]),
            )}
            return expected <= actual
    except _ERROR:
        return False


def _scope_coverage(required, collected, deselected, matching, records, paths, workers, global_issue, stop, bindings,
                    mcp_turns, directory):
    row = _requirement_row(required, global_issue)
    if global_issue:
        return row
    if len(collected) > 1:
        row["reasons"].append("ambiguous_collection")
        return row
    if not collected:
        if deselected:
            reason = "deselected"
            if reason in required["allow_na"]:
                row["status"] = "na"
        else:
            reason = "not_collected"
        row["reasons"].append(reason)
        return row

    if not matching:
        if collected[0].get("skip") is True:
            reason = "skipped"
        else:
            reason = "canceled" if stop else "never_started"
        row["reasons"].append(reason)
        if reason in required["allow_na"]:
            row["status"] = "na"
        return row

    pending = set()
    skipped = 0
    blanket_skip = "skipped" in required["allow_na"]
    conditions = {rule["condition"] for rule in required["allow_na"] if type(rule) is dict}
    physical_ids = set()
    execution_ids = set()
    for attempt in matching:
        # A teardown failure can schedule a retry after a native setup or call skip.
        if (attempt.get("state") in {"skipped", "rerun"}
                and _skipped_before_teardown(attempt.get("reports", []))):
            skipped += 1
            if not blanket_skip and conditions and not _verified_condition_skip(
                required, attempt, conditions, records, paths, workers,
            ):
                pending.add("unverified_skip_condition")
            continue
        if not _complete_trace(attempt):
            pending.add("incomplete_attempt")
            continue
        worker = workers.get((attempt.get("worker"), attempt.get("generation")))
        if (worker is None or worker.get("state") != "finished"
                or _slot_from_process(worker) != _slot_from_process(attempt)):
            pending.add("worker_unavailable")
            continue
        attempt_id = attempt.get("id")
        execution = _slot_from_process(attempt), attempt.get("execution_id")
        if type(attempt_id) is not str or attempt_id in physical_ids or execution in execution_ids:
            pending.add("conflicting_attempt")
            continue
        physical_ids.add(attempt_id)
        execution_ids.add(execution)
        if _observe_attempt(required, attempt, records, paths, row, bindings, mcp_turns, directory):
            row["attempts"].append(attempt_id)
        else:
            pending.add("source_unfulfilled")
    if skipped == len(matching):
        row["reasons"].extend(["skipped", *sorted(pending)])
        if blanket_skip or (conditions and not pending):
            row["status"] = "na"
        return row
    if len(row["attempts"]) < required["min_attempts"]:
        pending.add("too_few_attempts")
    row["reasons"].extend(sorted(pending))
    if not pending:
        row["status"] = "observed"
    return row


def _unavailable(inventory, reason):
    return {"status": "unknown", "issues": [reason], "sources": [],
            "requirements": [_requirement_row(required, reason) for required in inventory["required"]]}


def _coverage(start, final, directory, receipt_paths, *, companion_mappings=None):
    inventory = start["inventory"]
    attempts, sources = _array(final["attempts"]), _array(final["sources"])
    expected_workers, final_workers = _array(start["expected_workers"]), _array(final["workers"])
    mcp_requirements = {
        _identity_key(required): {source["slot"] for source in required["sources"]
                                  if source["profile"] == "mcp" and source["slot"] != "attempt"}
        for required in inventory["required"]
    }
    mcp_keys = {(slot, "mcp") for slots in mcp_requirements.values() for slot in slots}
    expected = _expected_sources(inventory, expected_workers, final_workers, attempts, sources) - mcp_keys
    issues = set(_array(final["issues"]))
    workers = {}
    duplicate_workers = set()

    def worker_key(worker):
        worker_id, generation = worker.get("worker"), worker.get("generation")
        if type(worker_id) is not str or type(generation) is not int or generation < 1:
            return None
        return worker_id, generation

    for worker in final_workers:
        key = worker_key(worker)
        if key is None or key in workers:
            duplicate_workers.add(key)
        if key is not None:
            workers[key] = worker
    for key in duplicate_workers:
        workers.pop(key, None)
    if duplicate_workers:
        issues.add("conflicting_worker")
    if not {worker_key(worker) for worker in expected_workers} <= workers.keys():
        issues.add("expected_worker_unavailable")

    global_issue = None
    if final["collection_status"] not in {"reconciled", "complete"}:
        global_issue = "collection_unavailable"
    elif final["attribution"] not in {"supported", "verified", "partial"}:
        global_issue = "assignment_unavailable"
    elif (start.get("collection_status") in {"reconciled", "complete"}
          and (start["collection"] != final["collection"] or start["deselected"] != final["deselected"])):
        global_issue = "collection_mismatch"

    collected, deselected, cases = defaultdict(list), defaultdict(list), defaultdict(list)
    for value in _array(final["collection"]):
        collected[_collection_key(value)].append(value)
    for value in _array(final["deselected"]):
        deselected[_collection_key(value)].append(value)
    for attempt in attempts:
        cases[attempt.get("slot")].append(attempt)
    for required in inventory["required"]:
        for item in collected[_identity_key(required)]:
            for attempt in cases[item.get("slot")]:
                owner = _slot_from_process(attempt)
                if owner:
                    expected.update((owner[0], source["profile"]) for source in required["sources"]
                                    if source["slot"] == "attempt" and source["profile"] != "mcp")

    candidates = defaultdict(list)
    for source in sources:
        candidates[_source_key(source)].append((source, directory, False))
    allowed_late = {_source_key(item) for item in inventory["late_sources"]}
    for source, parent, late in _receipt_sources(receipt_paths, start["manifest_id"], allowed_late, issues):
        candidates[_source_key(source)].append((source, parent, late))
    records, paths = _source_status(expected, candidates)
    bindings = _binding_owners(attempts, records, paths)
    if mcp_keys and companion_mappings is None and any(entry.get("mcp_slots") for entry in inventory["required"]):
        companion_mappings, _ = _companion_claims(start, final, directory)
    mcp_turns = defaultdict(list)
    available_mcp_slots = set()
    for mapping in companion_mappings or ():
        owner, source = mapping["owner"], mapping["source"]
        identity = _identity_key({**owner, "variant": owner["conditions"]["parameters"]})
        if source["slot"] in mcp_requirements.get(identity, ()):
            mcp_turns[owner["attempt_id"], owner["execution_id"], source["slot"]].append(source)
            available_mcp_slots.add(source["slot"])
    results = []
    for required in inventory["required"]:
        key = _identity_key(required)
        rows = collected[key]
        matching = cases.get(rows[0].get("slot"), []) if rows else []
        scope_issue = global_issue
        if scope_issue is None and final["attribution"] == "partial" and rows and not matching:
            scope_issue = "assignment_unavailable"
        results.append(_scope_coverage(required, rows, deselected[key], matching, records, paths,
                                       workers, scope_issue, final.get("stop_reason"), bindings,
                                       mcp_turns, directory))

    unhealthy_worker = any(item.get("state") != "finished" for item in final_workers)
    all_sources = all(value["status"] == "available" for value in records.values())
    all_scopes = all(row["status"] in {"observed", "na"} for row in results)
    if final.get("session_exit") not in {0, 1} or type(final.get("session_exit")) is not int:
        issues.add("session_did_not_complete")
    status = "observed" if not global_issue and not issues and not unhealthy_worker and all_scopes and all_sources else "unknown"
    # A concrete MCP slot can refer to different turns across attempts. Its
    # coverage is decided by the owning scope, including any allowed exception.
    sources = [*records.values(), *(
        {"slot": slot, "profile": profile, "status": "available" if slot in available_mcp_slots else "missing"}
        for slot, profile in sorted(mcp_keys)
    )]
    return {"status": status, "sources": sources, "requirements": results, "issues": sorted(issues)}


def _valid_manifest(value, kind):
    if (value.get("kind") != kind or type(value.get("schema")) is not int or value["schema"] != _SCHEMA
            or type(value.get("manifest_id")) is not str or not value["manifest_id"]):
        raise ValueError("unsupported pytest manifest")


def reconcile_manifests(start_path, final_path, *, inventory_path=None, receipt_paths=()):
    """Reopen the bundle without modifying it and verify expected portable files.

    A missing controller document is unknown even when SQLite files arrived. An
    independent inventory also allows readers to name missing cases if the start
    manifest never arrived. A late receipt must declare this manifest's ID and
    contain a source descriptor for a slot listed in the independent inventory.
    """
    inventory = {"required": []}
    if inventory_path is not None:
        inventory = _norm_inventory(_read_json(inventory_path)[0])
    try:
        start, start_sha = _read_json(start_path)
        _valid_manifest(start, _START)
        embedded = _norm_inventory(start.get("inventory"))
        if start.get("inventory_sha256") != sha256(_json_bytes(embedded)).hexdigest():
            return _unavailable(inventory, "inventory_mismatch")
        if inventory_path is not None and inventory != embedded:
            return _unavailable(inventory, "inventory_mismatch")
        inventory = start["inventory"] = embedded
    except (OSError, ValueError, RecursionError):
        return _unavailable(inventory, "start_manifest_unavailable")
    try:
        final, _ = _read_json(final_path)
        _valid_manifest(final, _FINAL)
        if final.get("complete") is not True:
            return _unavailable(inventory, "final_manifest_incomplete")
        if final["manifest_id"] != start["manifest_id"] or final.get("start_sha256") != start_sha:
            return _unavailable(inventory, "manifest_mismatch")
        if final.get("inventory_sha256") != start["inventory_sha256"]:
            return _unavailable(inventory, "inventory_mismatch")
        return _coverage(start, final, Path(final_path).parent, receipt_paths)
    except (OSError, ValueError, AttributeError, KeyError, TypeError, RecursionError):
        return _unavailable(inventory, "final_manifest_unavailable")


def _mcp_turn_key(source):
    return source["sha256"], source["run_id"], source["turn_id"]


def _companion_execution(attempt, identity, source, path, manifest):
    execution_id = _text(attempt["execution_id"])
    with _source_reader(path) as reader:
        rows = reader.execute(
            "SELECT r.project_id, r.suite_id, r.build_id, e.scenario_id, e.scenario_version, e.conditions_json "
            "FROM scenario_executions AS e JOIN runs AS r ON r.run_id=e.run_id "
            "WHERE e.run_id=? AND e.execution_id=? AND e.ended_at IS NOT NULL",
            (source["run_id"], execution_id),
        ).fetchall()
    if len(rows) != 1:
        raise ValueError("MCP companion owner has no finalized execution")
    project, suite, build, scenario, version, conditions_json = rows[0]
    conditions = {"scope": "test", "parameters": identity["variant"]}
    if (scenario != identity["scenario"] or version != identity["version"] or build != manifest["build_id"]
            or json.loads(conditions_json) != conditions):
        raise ValueError("MCP companion execution identity does not match")
    return {
        "project_id": _text(project), "suite_id": _text(suite), "suite_run_id": manifest["manifest_id"],
        "logical_execution_id": _label(attempt["slot"]), "attempt_id": _text(attempt["id"]),
        "execution_id": execution_id, "behavior_run_id": source["run_id"], "behavior_source_slot": source["slot"],
        "scenario": scenario, "version": version, "conditions": conditions,
    }


def _companion_claims(start, final, directory):
    """Rebuild mappings from controller assignment and the two portable files."""
    if (final.get("collection_status") not in {"reconciled", "complete"}
            or final.get("attribution") not in {"verified", "supported", "partial"}
            or (start.get("collection_status") in {"reconciled", "complete"}
                and start["collection"] != final["collection"])):
        return [], {"companion_assignment_unavailable"}
    slots = {_identity_key(entry): set(entry.get("mcp_slots", ())) for entry in start["inventory"]["required"]}
    declared = set().union(*slots.values())
    collection = defaultdict(list)
    for entry in _array(final["collection"]):
        collection[entry["slot"]].append(entry)
    expected_workers = defaultdict(list)
    for worker in _array(start["expected_workers"]):
        expected_workers[worker.get("worker")].append(worker)
    final_workers = _array(final["workers"])
    workers = defaultdict(list)
    for worker in final_workers:
        workers[worker.get("worker"), worker.get("generation")].append(worker)
    attempts = _array(final["attempts"])
    attempt_ids, executions = defaultdict(int), defaultdict(int)
    for attempt in attempts:
        attempt_ids[attempt.get("id")] += 1
        executions[_slot_from_process(attempt), attempt.get("execution_id")] += 1
    candidates = defaultdict(list)
    for source in _array(final["sources"]):
        candidates[_source_key(source)].append((source, directory, False))
    records, paths = _source_status(candidates, candidates)
    bindings = _binding_owners([*attempts, *final_workers], records, paths, kind=_MCP_TURN_BINDING)
    by_turn = defaultdict(set)
    for binding, owners in bindings.items():
        # A legacy witness can reveal a conflict but cannot establish the full execution owner.
        by_turn[binding.partition(":")[0]].update((scope, binding) for scope in owners)
    issues, mappings, conflicts = set(), {}, set()
    for attempt in attempts:
        claims = attempt.get("mcp_turns", [])
        if claims == []:
            continue
        try:
            claim_list = _array(claims)
            entries = collection[attempt.get("slot")]
            process = _slot_from_process(attempt)
            worker_id, generation = attempt["worker"], attempt["generation"]
            worker_list = workers[worker_id, generation]
            expected = expected_workers[worker_id]
            if (len(entries) != 1 or len(worker_list) != 1 or worker_list[0].get("state") != "finished"
                    or _slot_from_process(worker_list[0]) != process or process not in paths
                    or attempt_ids[attempt.get("id")] != 1 or executions[process, attempt.get("execution_id")] != 1
                    or attempt.get("state") not in (_FINISHED_ATTEMPTS | {"skipped"})):
                raise ValueError("MCP companion attempt is unavailable or ambiguous")
            worker = worker_list[0]
            if (type(generation) is not int or len(expected) != 1
                    or type(expected[0].get("generation")) is not int or generation < expected[0]["generation"]
                    or (generation == expected[0]["generation"] and process != _slot_from_process(expected[0]))
                    or (worker.get("path") is not None and worker["path"] != records[process]["path"])):
                raise ValueError("MCP companion attempt worker is unsupported")
            identity = _identity(entries[0])
            owner = _companion_execution(attempt, identity, records[process], paths[process], final)
        except (*_ERROR, KeyError, TypeError):
            issues.add("companion_owner_unavailable")
            continue
        for claim in claim_list:
            try:
                source = _mcp_turn_descriptor(claim)
                if source["slot"] not in slots.get(_identity_key(identity), ()):
                    raise ValueError("MCP companion source slot is undeclared")
                verified = snapshot_mcp_turn(directory / source["path"], slot=source["slot"],
                                             run_id=source["run_id"], turn_id=source["turn_id"])
                if source != verified:
                    raise ValueError("MCP companion source fingerprint does not match")
                witnesses = {
                    (slot, scope, binding) for slot in declared
                    for scope, binding in by_turn.get(
                        _source_binding_id({**source, "slot": slot}, source["turn_id"]), (),
                    )
                }
                expected_scope = (owner["behavior_run_id"], owner["execution_id"])
                if len(witnesses) > 1:
                    issues.add("companion_ownership_conflict")
                    continue
                if {(slot, scope) for slot, scope, _ in witnesses} != {(source["slot"], expected_scope)}:
                    raise ValueError("MCP companion does not have a unique authorized owner")
                expected_binding = _mcp_owner_binding_id(
                    source, suite_run_id=owner["suite_run_id"], logical_slot=owner["logical_execution_id"],
                    attempt_id=owner["attempt_id"],
                )
                if (source["slot"], expected_scope, expected_binding) not in witnesses:
                    issues.add("companion_attempt_unverified")
                    continue
            except _ERROR:
                issues.add("companion_claim_unverified")
                continue
            key = _mcp_turn_key(source)
            mapping = {"source": source, "owner": owner}
            if key in mappings and mappings[key] != mapping:
                conflicts.add(key)
            mappings[key] = mapping
    if conflicts:
        issues.add("companion_ownership_conflict")
    unchanged = set()
    for process, path in paths.items():
        source = records[process]
        try:
            if _file_fingerprint(path) == (source["size"], source["sha256"]):
                unchanged.add(source["run_id"])
        except OSError:
            continue
    admitted = [mappings[key] for key in sorted(mappings.keys() - conflicts)
                if mappings[key]["owner"]["behavior_run_id"] in unchanged]
    if len(admitted) < len(mappings) - len(conflicts):
        issues.add("companion_owner_unavailable")
    return admitted, issues


def _companion_value(start, final, start_sha, final_sha, directory, *, claims=None):
    mappings, issues = _companion_claims(start, final, directory) if claims is None else claims
    return {"schema": _SCHEMA, "kind": _COMPANION, "manifest_id": final["manifest_id"],
            "build_id": final["build_id"], "start_sha256": start_sha, "final_sha256": final_sha,
            "mappings": mappings, "issues": sorted(issues)}


def reconcile_companion(start_path, final_path, companion_path, *, inventory_path=None):
    """Return locally verified MCP turn mappings and reasons for rejected evidence.

    Bring the schema 6 and schema 7 files beside the controller manifests.
    Invalid, missing or conflicting evidence cannot establish an owner.
    """
    try:
        start, start_sha = _read_json(start_path)
        final, final_sha = _read_json(final_path)
        companion, _ = _read_json(companion_path)
        _valid_manifest(start, _START)
        _valid_manifest(final, _FINAL)
        _valid_manifest(companion, _COMPANION)
        inventory = _norm_inventory(start["inventory"])
        inventory_sha = sha256(_json_bytes(inventory)).hexdigest()
        if (not any(entry.get("mcp_slots") for entry in inventory["required"])
                or final.get("complete") is not True or final["manifest_id"] != start["manifest_id"]
                or final.get("start_sha256") != start_sha or final.get("build_id") != start.get("build_id")
                or inventory_sha != final.get("inventory_sha256") or inventory_sha != start.get("inventory_sha256")
                or (inventory_path is not None and _norm_inventory(_read_json(inventory_path)[0]) != inventory)):
            raise ValueError("MCP companion does not match the controller manifests")
        start["inventory"] = inventory
        verified = _companion_value(start, final, start_sha, final_sha, Path(final_path).parent)
        fields = verified.keys() - {"mappings", "issues"}
        if any(companion.get(key) != verified[key] for key in fields):
            raise ValueError("MCP companion does not match the controller manifests")
        supplied = _array(companion.get("mappings"))
    except (*_ERROR, AttributeError, KeyError, TypeError, RecursionError):
        return {"mappings": [], "issues": ["companion_unavailable"]}

    expected = {_mcp_turn_key(mapping["source"]): mapping for mapping in verified["mappings"]}
    admitted = {}
    issues = set(verified["issues"])
    for mapping in supplied:
        try:
            key = _mcp_turn_key(_mcp_turn_descriptor(mapping["source"]))
            if mapping != expected.get(key):
                raise ValueError("MCP companion mapping is unsupported")
            if key in admitted:
                issues.add("duplicate_companion_mapping")
            admitted[key] = expected[key]
        except (KeyError, TypeError, ValueError):
            issues.add("companion_mapping_unverified")
    if expected.keys() - admitted.keys():
        issues.add("companion_mapping_missing")
    return {**verified, "mappings": [admitted[key] for key in sorted(admitted)], "issues": sorted(issues)}


def _slots_ledger(collection, deselected, attempts, attribution, stop):
    by_slot = defaultdict(list)
    for attempt in attempts:
        by_slot[attempt.get("slot")].append(attempt)
    slots = []
    for item in collection:
        physical = by_slot.get(item["slot"], [])
        if physical:
            state = physical[-1]["state"]
        elif attribution not in {"supported", "verified"}:
            state = "unknown"
        elif stop:
            state = "canceled"
        else:
            state = "never_started"
        slot = {**item, "state": state, "attempts": [attempt["id"] for attempt in physical]}
        if state == "canceled":
            slot["reason"] = stop
        slots.append(slot)
    slots.extend({**item, "state": "deselected", "attempts": []} for item in deselected)
    return slots


class InventoryManifest:
    """Write immutable controller documents about a pre-collection inventory."""

    def __init__(self, inventory_path, base_path, *, build_id, scheduler):
        self.start_path = Path(f"{base_path}.start.json")
        self.final_path = Path(f"{base_path}.final.json")
        self.companion_path = Path(f"{base_path}.companion.json")
        self.inventory = _norm_inventory(_read_json(inventory_path)[0])
        self._has_companion = any(entry.get("mcp_slots") for entry in self.inventory["required"])
        if (self.start_path.exists() or self.final_path.exists()
                or (self._has_companion and self.companion_path.exists())):
            raise FileExistsError("pytest manifest output already exists")
        self._common = {"schema": _SCHEMA, "manifest_id": uuid4().hex, "build_id": _text(build_id),
                        "scheduler": _label(scheduler), "inventory_sha256": sha256(_json_bytes(self.inventory)).hexdigest()}
        self._start = None
        self._start_sha = None

    @property
    def suite_run_id(self):
        return self._common["manifest_id"]

    @property
    def started(self):
        return self._start is not None

    def write_start(self, *, collection, deselected, expected_workers, collection_status):
        value = {**self._common, "kind": _START, "inventory": self.inventory,
                 "collection": collection, "deselected": deselected, "expected_workers": expected_workers,
                 "collection_status": collection_status}
        self._start_sha = atomic_json(self.start_path, value)
        self._start, _ = _read_json(self.start_path)

    def write_final(self, *, collection, deselected, workers, attempts, sources,
                    session_exit, collection_status, attribution, issues=(), receipt_paths=(), stop_reason=None):
        value = {**self._common, "kind": _FINAL, "complete": True, "start_sha256": self._start_sha,
                 "collection": collection, "deselected": deselected, "workers": workers, "attempts": attempts,
                 "sources": sources, "session_exit": session_exit, "collection_status": collection_status,
                 "attribution": attribution, "issues": list(issues), "stop_reason": stop_reason,
                 "slots": _slots_ledger(collection, deselected, attempts, attribution, stop_reason)}
        claims = None
        if self._start is None:
            value["coverage"] = _unavailable(self.inventory, "start_manifest_unavailable")
        else:
            directory = self.final_path.parent
            if self._has_companion:
                claims = _companion_claims(self._start, value, directory)
            mappings = claims[0] if claims is not None else ()
            value["coverage"] = _coverage(self._start, value, directory, receipt_paths, companion_mappings=mappings)
        final_sha = atomic_json(self.final_path, value)
        if claims is not None:
            companion = _companion_value(self._start, value, self._start_sha, final_sha, directory, claims=claims)
            atomic_json(self.companion_path, companion)
