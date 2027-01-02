"""One conservative host-evidence policy over a complete owned read snapshot."""
from ._inspect_common import invalid, json_object, run_read, validate_int
from ._inspect_checks import _check, _count, _gate_relation, _item, _model_complete_required, _status, request_binding_state
from ._inspect_diagnostics import _preparation
from ._inspect_records import HEALTH_REASONS, LOSS_REASONS, event_complete
from ._inspect_relations import (
    answer_rows, decision_state, event_row, incomplete_refused_or_deferred_decisions,
    later_conversation_requests, refused_or_deferred_decisions, relation_state, request_info,
)


ACTIVITY = ("turns", "model_requests", "model_responses", "decisions", "tool_calls", "answer_occurrences")
_BOUNDARIES = {
    "model.request": "model", "model.response": "model", "model.tool_call": "model",
    "host.dispatch": "host", "host.tool_result": "host",
    "host.operation": "host", "host.measurement": "host", "host.check": "host",
    "mcp.request": "mcp", "mcp.response": "mcp",
}
_VALID_BOUNDARY_SETS = (
    frozenset(("model", "host", "mcp")),
    frozenset(("model", "host")),
    frozenset(("mcp",)),
    frozenset(("host",)),
)


def _resolve_policy(run_coverage, expect, minimum, *, has_mcp_activity=True, has_answerable_decisions=True):
    if expect is not None:
        resolved_expect = frozenset(expect)
    else:
        producers = run_coverage.get("producers")
        if type(producers) is dict:
            present = frozenset(name for name in ("model", "host", "mcp")
                                if type(producers.get(name)) is str and producers[name])
            if "mcp" in present and producers.get("mcp") == "easy.mcp" and not has_mcp_activity:
                reduced = present - {"mcp"}
                if reduced in _VALID_BOUNDARY_SETS:
                    present = reduced
            resolved_expect = present if present in _VALID_BOUNDARY_SETS else frozenset(("model", "host", "mcp"))
        else:
            resolved_expect = frozenset(("model", "host", "mcp"))
    if minimum is not None:
        if "model" in resolved_expect and not any(value > 0 for name, value in minimum.items() if name != "turns"):
            invalid("invalid_activity", "At least one non-turn activity minimum must be positive; for example --min-answer-occurrences 1.")
        resolved_minimum = dict(minimum)
    elif resolved_expect == frozenset(("mcp",)):
        resolved_minimum = {"tool_calls": 1}
    elif resolved_expect == frozenset(("host",)):
        resolved_minimum = {"turns": 1}
    elif has_answerable_decisions:
        resolved_minimum = {"answer_occurrences": 1}
    else:
        resolved_minimum = {"model_responses": 1}
    return resolved_expect, resolved_minimum


def _has_refused_or_deferred_dispatch(ctx, decision_event_id):
    return ctx.connection.execute(
        """SELECT 1 FROM links l
           JOIN observed_events d ON d.run_id=l.run_id AND d.event_id=l.target_event_id
           WHERE l.run_id=? AND l.relation='dispatch_source' AND l.source_event_id=?
             AND d.kind='host.dispatch' AND d.boundary='host'
             AND d.state IN ('refuse', 'defer')
           LIMIT 1""",
        (ctx.run_id, decision_event_id),
    ).fetchone() is not None


def _attribution(ctx, operation):
    """Validate explicit identities, not name/argument similarity or an ID alone."""
    start = event_row(ctx, ctx.run_id, operation["start_event_id"], observed=True)
    if start is None:
        return "unknown", "operation_witness_unavailable"
    decision = None
    if operation["decision_id"] is not None:
        rows = ctx.connection.execute("""SELECT * FROM observed_events
            WHERE run_id=? AND decision_id=? AND kind='model.tool_call' LIMIT 2""",
            (ctx.run_id, operation["decision_id"])).fetchall()
        if len(rows) > 1:
            return "fail", "decision_identity_conflict"
        decision = rows[0] if rows else None
        state, reason = decision_state(ctx, ctx.run_id, decision, start)
        if state != "pass":
            return state, reason
        if operation["model_call_id"] != decision["model_call_id"]:
            return "fail", "operation_model_conflict"
    if operation["link_basis"] == "propagated":
        if decision is None:
            return "unknown", "decision_unavailable"
        if _has_refused_or_deferred_dispatch(ctx, decision["event_id"]):
            return "fail", "dispatch_execution_conflict"
        return "pass", None
    if operation["link_basis"] != "host_hook":
        return "unknown", "operation_attribution_unavailable"
    dispatch = event_row(ctx, ctx.run_id, operation["dispatch_event_id"], observed=True)
    if dispatch is None:
        return "unknown", "dispatch_unavailable"
    if dispatch["kind"] != "host.dispatch" or dispatch["boundary"] != "host":
        return "fail", "wrong_dispatch_kind"
    if dispatch["sequence"] >= start["sequence"] or dispatch["state"] not in {"execute", "local"}:
        return "fail", "dispatch_execution_conflict"
    if event_complete(dispatch) is not True:
        return "unknown", "dispatch_incomplete"
    sources = json_object(dispatch["details_json"]).get("decision_event_ids")
    if type(sources) is not list or any(type(value) is not str or not value for value in sources):
        return "unknown", "dispatch_sources_unavailable"
    links = ctx.connection.execute("""SELECT * FROM links WHERE run_id=?
        AND relation='dispatch_source' AND target_event_id=? ORDER BY link_id""",
        (ctx.run_id, dispatch["event_id"])).fetchall()
    if set(sources) != {link["source_event_id"] for link in links}:
        return "fail", "dispatch_sources_conflict"
    source_models = {}
    for link in links:
        ctx.check_deadline()
        state, reason = relation_state(ctx, ctx.run_id, link)
        if state != "pass":
            return state, reason
        source = event_row(ctx, ctx.run_id, link["source_event_id"], observed=True)
        state, reason = decision_state(ctx, ctx.run_id, source, dispatch)
        if state != "pass":
            return state, reason
        source_models[source["event_id"]] = source["model_call_id"]
    if decision is not None and decision["event_id"] not in source_models:
        return "fail", "dispatch_decision_conflict"
    if decision is None:
        expected_model = next(iter(source_models.values())) if len(source_models) == 1 else None
        if operation["model_call_id"] != expected_model:
            return "fail", "dispatch_model_conflict"
    if any(_has_refused_or_deferred_dispatch(ctx, source_id) for source_id in source_models):
        return "fail", "dispatch_execution_conflict"
    # An authoritative, complete dispatch explicitly declaring no decision
    # sources is a host-initiated operation, rather than a fabricated choice.
    return "pass", None


def _comparison(ctx, answer):
    if answer["origin_status"] != "pass":
        return answer["origin_status"], answer["origin_reason"]
    if answer["origin"] not in {"mcp", "local"}:
        return "unknown", "result_unavailable"
    if answer["text_equal"] is True:
        return "pass", None
    if answer["text_equal"] is None and answer["comparison_reason"] != "text_paths_unavailable":
        return "unknown", answer["comparison_reason"]
    insertions = ctx.connection.execute("""SELECT * FROM links WHERE run_id=?
        AND relation='inserted_into' AND target_event_id=? AND target_pointer=? ORDER BY link_id LIMIT 2""",
        (ctx.run_id, answer["request_event_id"], answer["target_pointer"])).fetchall()
    if not insertions:
        if answer["text_equal"] is None:
            request = event_row(ctx, ctx.run_id, answer["request_event_id"], observed=True)
            diags = json_object(request["details_json"]).get("insertion_diagnostics") if request is not None else None
            if type(diags) is list and any(
                type(entry) is dict
                and entry.get("pointer") == answer["target_pointer"]
                and entry.get("reason") == "insertion_destination_mismatch"
                for entry in diags
            ):
                return "fail", "prepared_text_mismatch"
            return "unknown", answer["comparison_reason"]
        return "fail", "text_mismatch"
    if len(insertions) != 1:
        return "unknown", "preparation_ambiguous"
    prepared = _preparation(ctx, ctx.run_id, insertions[0])
    if prepared["state"] == "matches":
        return "pass", None
    if prepared["state"] == "differs":
        return "fail", "prepared_text_mismatch"
    return "unknown", prepared["reason"] or "preparation_unavailable"


def _run_capture_loss(run):
    policy = json_object(run["policy_json"])
    health = policy.get("health")
    counts = health.get("reason_counts") if type(health) is dict else None
    counts = counts if type(counts) is dict else {}
    valid = {key: counts[key] for key in HEALTH_REASONS if type(counts.get(key)) is int and counts[key] >= 0}
    if any(type(run[key]) is int and run[key] > 0 for key in ("dropped_events", "writer_errors")):
        return True
    if any(valid.get(key, 0) > 0 for key in LOSS_REASONS):
        return True
    if len(valid) != len(HEALTH_REASONS):
        return True
    return any(type(run[key]) is not int or run[key] < 0 for key in ("dropped_events", "writer_errors"))


def _gate(ctx, expect, minimum, answers):
    run = ctx.connection.execute(
        "SELECT coverage_json, close_state, policy_json, dropped_events, writer_errors FROM runs WHERE run_id=?",
        (ctx.run_id,),
    ).fetchone()
    run_coverage = json_object(run["coverage_json"])
    run_close_state = run["close_state"]
    run_open = run_close_state == "open"
    has_mcp_activity = (
        ctx.connection.execute(
            "SELECT 1 FROM events WHERE run_id=? AND (boundary='mcp' OR kind IN ('mcp.request','mcp.response')) LIMIT 1",
            (ctx.run_id,),
        ).fetchone() is not None
        or ctx.connection.execute(
            "SELECT 1 FROM operations WHERE run_id=? LIMIT 1",
            (ctx.run_id,),
        ).fetchone() is not None
    )
    decisions = ctx.connection.execute(
        "SELECT * FROM observed_events WHERE run_id=? AND kind='model.tool_call' ORDER BY sequence,event_id",
        (ctx.run_id,),
    ).fetchall()
    refused_decisions = refused_or_deferred_decisions(ctx, ctx.run_id) if decisions else set()
    incomplete_refused = (
        incomplete_refused_or_deferred_decisions(ctx, ctx.run_id, refused=refused_decisions)
        if decisions else set()
    )
    has_answerable_decisions = any(
        decision["event_id"] not in refused_decisions and decision["event_id"] not in incomplete_refused
        for decision in decisions
    )
    resolved_expect, resolved_minimum = _resolve_policy(
        run_coverage, expect, minimum,
        has_mcp_activity=has_mcp_activity,
        has_answerable_decisions=has_answerable_decisions,
    )
    data, shrink = _check(ctx, resolved_expect, dispatch_comparisons=False, link_validator=_gate_relation)
    items, stats = data["items"], data["stats"]
    extra = {name: _item(name, unit) for name, unit in (
        ("model_coverage", "declaration"), ("complete_turns", "turn"),
        ("authoritative_observations", "event"), ("answer_comparisons", "answer_occurrence"),
        ("decision_accountability", "model.tool_call"),
        ("tool_attribution", "tools/call"), ("tool_witnesses", "mcp.event"),
        ("host_outcomes", "host_outcome"),
        ("minimum_activity", "expectation"),
        ("evidence_bounds", "evaluation"))}
    items.extend(extra.values())
    require_run_model = _model_complete_required(run_coverage)
    need_model_coverage = "model" in resolved_expect or require_run_model
    host_outcomes_enabled = resolved_expect == frozenset(("host",))
    tool_attribution_enabled = resolved_expect != frozenset(("mcp",))
    decision_accountability_enabled = "model" in resolved_expect
    if need_model_coverage:
        complete = run_coverage.get("model_complete")
        _count(extra["model_coverage"], "pass" if complete is True else "unknown",
               {"run_id": ctx.run_id}, "model_coverage_unavailable")
    rerun_turns = set()
    turns_complete = {}
    host_non_rerun_turns = 0
    host_skipped_turns = 0
    for turn in ctx.connection.execute("SELECT * FROM turns WHERE run_id=? ORDER BY started_at,turn_id", (ctx.run_id,)):
        ctx.check_deadline()
        turn_coverage = json_object(turn["coverage_json"])
        need_turn_model = need_model_coverage or _model_complete_required(turn_coverage, run_coverage)
        complete = (bool(turn["ended_at"]) and turn["capture_state"] == "complete"
                    and (not need_turn_model or turn_coverage.get("model_complete") is True))
        turns_complete[turn["turn_id"]] = complete
        _count(extra["complete_turns"], "pass" if complete else "unknown",
               {"turn_id": turn["turn_id"]}, "turn_incomplete")
        if host_outcomes_enabled and turn["ended_at"]:
            outcome = turn["host_outcome"]
            if outcome == "rerun":
                rerun_turns.add(turn["turn_id"])
            else:
                host_non_rerun_turns += 1
                if outcome == "skipped":
                    host_skipped_turns += 1
                if outcome in {"returned", "passed", "skipped"}:
                    _count(extra["host_outcomes"], "pass", {"turn_id": turn["turn_id"]}, None)
                elif outcome in {"failed", "error", "cancelled"}:
                    _count(extra["host_outcomes"], "fail", {"turn_id": turn["turn_id"]}, "host_turn_" + outcome)
                else:
                    _count(extra["host_outcomes"], "unknown", {"turn_id": turn["turn_id"]}, "host_turn_outcome_unknown")
    if host_outcomes_enabled:
        for event in ctx.connection.execute("""SELECT event_id, turn_id, kind, state FROM observed_events
                WHERE run_id=? AND kind IN ('host.check','host.operation')
                ORDER BY sequence,event_id""", (ctx.run_id,)):
            ctx.check_deadline()
            if event["turn_id"] in rerun_turns:
                continue
            state = event["state"]
            if event["kind"] == "host.check":
                if state in {"pass", "not_applicable", "skip"}:
                    _count(extra["host_outcomes"], "pass", {"event_id": event["event_id"]}, None)
                elif state == "fail":
                    _count(extra["host_outcomes"], "fail", {"event_id": event["event_id"]}, "host_check_failed")
                else:
                    _count(extra["host_outcomes"], "unknown", {"event_id": event["event_id"]}, "host_check_unknown")
            else:
                if state in {"ok", "skip"}:
                    _count(extra["host_outcomes"], "pass", {"event_id": event["event_id"]}, None)
                elif state in {"error", "timeout", "cancelled"}:
                    _count(extra["host_outcomes"], "fail", {"event_id": event["event_id"]}, "host_operation_" + state)
                else:
                    _count(extra["host_outcomes"], "unknown", {"event_id": event["event_id"]}, "host_operation_unknown")
    for event in ctx.connection.execute("""SELECT e.*,o.event_id AS authoritative
            FROM events e LEFT JOIN observed_events o ON o.run_id=e.run_id AND o.event_id=e.event_id
            WHERE e.run_id=? ORDER BY e.sequence,e.event_id""", (ctx.run_id,)):
        ctx.check_deadline()
        reason = "non_authoritative" if not event["authoritative"] else "observation_incomplete" if event_complete(event) is not True else None
        state = "unknown" if reason else "pass"
        if event["kind"] in _BOUNDARIES and event["boundary"] != _BOUNDARIES[event["kind"]]:
            state, reason = "fail", "event_boundary_conflict"
        _count(extra["authoritative_observations"], state,
               {"event_id": event["event_id"]}, reason)
    excluded, answer_witnesses = [], []
    excluded_count = mcp_answer_count = answer_count = 0
    answered_decisions = set()
    request_states = {}
    for answer in answer_rows(ctx, ctx.run_id):
        answer_count += 1
        mcp_answer_count += answer["origin"] == "mcp"
        request_states.setdefault(answer["request_event_id"], set()).add(answer["association_state"])
        if answer["association_state"] == "linked":
            answered_decisions.add(answer["source_event_id"])
        ids = {key: answer[key] for key in ("request_event_id", "source_event_id", "result_event_id",
               "dispatch_event_id", "binding_witness_event_id", "link_id", "target_pointer")}
        if answers == "mcp" and answer["origin"] == "local":
            excluded_count += 1
            state, reason = "excluded", "local_result_comparison_excluded"
            if len(excluded) < 10:
                excluded.append({"ids": ids, "reason": reason})
        else:
            state, reason = _comparison(ctx, answer)
            _count(extra["answer_comparisons"], state, ids, reason)
        if len(answer_witnesses) < 10:
            answer_witnesses.append({"ids": ids, "origin": answer["origin"],
                "origin_reason": answer["origin_reason"], "status": state, "reason": reason,
                "text_equal": answer["text_equal"], "comparison_reason": answer["comparison_reason"],
                "preparation": (
                    "matches" if state == "pass" and answer["text_equal"] is not True
                    else "differs" if reason == "prepared_text_mismatch"
                    else "unknown"
                )})
    if answers == "mcp":
        scoped = _item("mcp_answer_scope", "answer_occurrence")
        items.append(scoped)
        _count(scoped, "pass" if mcp_answer_count else "unknown", {}, "no_mcp_answers_in_scope")
    if decision_accountability_enabled:
        run_model_complete = run_coverage.get("model_complete") is True
        run_capture_loss = _run_capture_loss(run)
        for decision in decisions:
            ctx.check_deadline()
            decision_event_id = decision["event_id"]
            ids = {
                "decision_event_id": decision_event_id,
                "decision_id": decision["decision_id"],
                "model_call_id": decision["model_call_id"],
                "turn_id": decision["turn_id"],
            }
            if decision_event_id in answered_decisions or decision_event_id in refused_decisions:
                _count(extra["decision_accountability"], "pass", ids, None)
                continue
            if event_complete(decision) is not True:
                _count(extra["decision_accountability"], "unknown", ids, "decision_incomplete")
                continue
            if decision_event_id in incomplete_refused:
                _count(extra["decision_accountability"], "unknown", ids, "dispatch_incomplete")
                continue
            later = later_conversation_requests(ctx, ctx.run_id, decision)
            later_unknown = False
            for req in later:
                later_info = request_info(ctx, ctx.run_id, req["event_id"])
                later_state, _ = request_binding_state(ctx, later_info, request_states.get(req["event_id"], ()))
                if later_state != "pass":
                    later_unknown = True
                    break
            if later_unknown:
                _count(extra["decision_accountability"], "unknown", ids, "answer_bindings_unavailable")
            elif run_open:
                _count(extra["decision_accountability"], "unknown", ids, "run_open")
            elif run_close_state != "clean":
                _count(extra["decision_accountability"], "unknown", ids, "capture_not_closed_cleanly")
            elif run_capture_loss:
                _count(extra["decision_accountability"], "unknown", ids, "recorded_capture_loss")
            elif not run_model_complete:
                _count(extra["decision_accountability"], "unknown", ids, "model_coverage_unavailable")
            elif decision["turn_id"] is not None and turns_complete.get(decision["turn_id"]) is not True:
                _count(extra["decision_accountability"], "unknown", ids, "turn_incomplete")
            else:
                _count(extra["decision_accountability"], "fail", ids, "unanswered_decision")
    if tool_attribution_enabled:
        for operation in ctx.connection.execute("SELECT * FROM operations WHERE run_id=? AND method='tools/call' ORDER BY started_at,operation_id", (ctx.run_id,)):
            ctx.check_deadline()
            state, reason = _attribution(ctx, operation)
            _count(extra["tool_attribution"], state, {"operation_id": operation["operation_id"]}, reason)
    # Visit every endpoint, including extra endpoints reusing an otherwise
    # valid operation. Operation-row validation alone cannot see those claims.
    identities = ("turn_id", "model_call_id", "decision_id", "client_id", "server_key", "method", "name")
    for event in ctx.connection.execute("""SELECT * FROM observed_events
            WHERE run_id=? AND method='tools/call' AND kind IN ('mcp.request','mcp.response')
            ORDER BY sequence,event_id""", (ctx.run_id,)):
        ctx.check_deadline()
        operation = ctx.connection.execute("SELECT * FROM operations WHERE run_id=? AND operation_id=?",
                                           (ctx.run_id, event["operation_id"])).fetchone()
        state, reason = "pass", None
        if operation is None:
            state, reason = "unknown", "operation_unavailable"
        elif event["boundary"] != "mcp":
            state, reason = "fail", "operation_boundary_conflict"
        elif (event["event_id"] != operation["start_event_id" if event["kind"] == "mcp.request" else "end_event_id"]
              or any(event[field] != operation[field] for field in identities)):
            state, reason = "fail", "operation_witness_conflict"
        _count(extra["tool_witnesses"], state, {"event_id": event["event_id"]}, reason)
    stats["tool_calls"] = ctx.connection.execute("SELECT count(*) FROM observed_events WHERE run_id=? AND kind='mcp.request' AND method='tools/call'", (ctx.run_id,)).fetchone()[0]
    actual = {name: stats[name] for name in ACTIVITY}
    bindings_unknown = (
        stats.get("unresolved_answers", 0) > 0
        or any(item["unknown"] > 0 for item in items if item["id"] in ("answer_bindings", "request_structure"))
    )
    run_model_complete_flag = run_coverage.get("model_complete") is True
    for name, value in resolved_minimum.items():
        if actual[name] >= value:
            _count(extra["minimum_activity"], "pass", {"count": name}, None)
        elif run_open:
            _count(extra["minimum_activity"], "unknown", {"count": name}, "run_open")
        elif minimum is None and name == "answer_occurrences" and bindings_unknown:
            _count(extra["minimum_activity"], "unknown", {"count": name}, "answer_bindings_unavailable")
        elif minimum is None and name == "answer_occurrences" and not run_model_complete_flag:
            _count(extra["minimum_activity"], "unknown", {"count": name}, "model_coverage_unavailable")
        else:
            _count(extra["minimum_activity"], "fail", {"count": name}, "minimum_not_met")
    # Sampling failure witnesses is safe because the intact item counts remain.
    # Any other cutoff could hide evidence and cannot establish a pass. This is
    # recorded before the shared envelope fitter can prune diagnostic samples.
    bounded = not ctx.diagnostics_omitted["cutoffs"] and all(entry["code"] == "witness_limit" for entry in ctx.cutoffs)
    _count(extra["evidence_bounds"], "pass" if bounded else "unknown", {}, "evidence_cutoff")
    for item in items:
        item["status"] = _status(item)
        item["witnesses_omitted"] = item["failed"] + item["unknown"] - len(item["witnesses"])
    data.update(expectations={"boundaries": sorted(resolved_expect), "min_activity": dict(resolved_minimum), "answers": answers},
                excluded_count=excluded_count, excluded=excluded,
                excluded_omitted_count=excluded_count - len(excluded),
                mcp_answer_count=mcp_answer_count, answer_witnesses=answer_witnesses,
                answer_witnesses_omitted_count=answer_count - len(answer_witnesses),
                actual_activity=actual, evaluation_complete=True,
                required_failures=[item["id"] for item in items if item["status"] == "fail"],
                required_unknowns=[item["id"] for item in items if item["status"] == "unknown"])
    data["status"] = "fail" if data["required_failures"] else "unknown" if data["required_unknowns"] else "pass"
    if host_outcomes_enabled and host_non_rerun_turns > 0 and host_skipped_turns == host_non_rerun_turns:
        data["all_turns_skipped"] = True

    def bounded_samples():
        for samples, omitted in ((answer_witnesses, "answer_witnesses_omitted_count"),
                                 (excluded, "excluded_omitted_count")):
            if samples:
                samples.pop()
                data[omitted] += 1
                return True
        before = sum(len(item["witnesses"]) for item in items)
        changed = shrink()
        if changed:
            assert sum(len(item["witnesses"]) for item in items) == before - 1
            for item in items:
                item["witnesses_omitted"] = item["failed"] + item["unknown"] - len(item["witnesses"])
        return changed
    return data, bounded_samples


def gate(path, run_id=None, *, expect=None, min_activity=None, answers="all", max_output_bytes=65536, timeout=10.0):
    """Verify complete host evidence against explicit coverage and activity.

    A completed read has status pass, fail or unknown. Read/timeout/output errors
    have ok=False and never carry a partial success verdict. Samples do not bound
    evaluation; raw comparisons remain unchanged by valid preparation evidence.
    answers="mcp" excludes only validated local result comparisons, never other
    evidence checks. Exclusion counts include every occurrence, including replay.
    """
    def validate():
        if type(answers) is not str or answers not in {"all", "mcp"}:
            invalid("invalid_answers", "answers must be all (default) or explicit mcp scope.")
        if expect is not None and (
                type(expect) not in (list, tuple, set, frozenset)
                or any(type(name) is not str or name not in {"model", "host", "mcp"} for name in expect)
                or len(set(expect)) != len(expect)
                or frozenset(expect) not in _VALID_BOUNDARY_SETS):
            invalid("invalid_expect",
                    "gate requires distinct expected boundaries forming a valid profile "
                    "(model+host[+mcp], mcp, or host). Omit expect to infer from the recording.")
        if min_activity is not None:
            if type(min_activity) is not dict or not min_activity or any(type(name) is not str or name not in ACTIVITY for name in min_activity):
                invalid("invalid_activity", "Supply named minimum activity counts for gate; for example --min-answer-occurrences 1.")
            for value in min_activity.values():
                validate_int(value, 0, 2**63 - 1, "min_activity")
            if not any(value > 0 for value in min_activity.values()):
                invalid("invalid_activity", "At least one activity minimum must be positive.")
            if expect is not None and "model" in expect and not any(value > 0 for name, value in min_activity.items() if name != "turns"):
                invalid("invalid_activity", "At least one non-turn activity minimum must be positive; for example --min-answer-occurrences 1.")

    return run_read("gate", path, {"run_id": run_id},
                    lambda ctx: _gate(ctx, expect, min_activity, answers), max_output_bytes=max_output_bytes,
                    no_content=True, timeout=timeout, validate=validate)
