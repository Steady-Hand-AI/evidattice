"""Small text views of existing bounded inspection results, with IDs intact."""
import json
import re

from ._inspect_records import is_proxy_coverage


_SIMPLE_TAG_KEY = re.compile(r"^[A-Za-z0-9_.-]+$")


def _label(value):
    # Recording labels are untrusted; escape controls, including terminal ESC.
    return json.dumps(value, ensure_ascii=True)


def _activity(counts):
    return " ".join(name + "=" + str(value) for name, value in counts.items())


def render(result, max_output_bytes=65536, *, selected_path=None, call_numbers=None):
    lines = []
    if result["ok"] and result["operation"] == "gate":
        data = result["data"]
        lines.extend(["VERDICT: " + data["status"].upper(),
                      "Answer comparison scope: " + data["expectations"]["answers"],
                      "Excluded local answer occurrences (including replay): " + str(data["excluded_count"]) +
                      ("; local forwarding is not verified." if data["excluded_count"] else ""),
                      "Evaluation complete: " + str(data["evaluation_complete"]).lower(),
                      "Expected: boundaries " + ",".join(data["expectations"]["boundaries"]) + "; minimum "
                      + (_activity(data["expectations"]["min_activity"]) or "none"),
                      "Actual: " + _activity(data["actual_activity"])])
    if selected_path is not None:
        lines.append("Selected recording: " + _label(str(selected_path)))
    if not result["ok"]:
        error = result["error"]
        lines.append("Inspection unavailable: " + error["code"] + " (" + error["reason"] + ")")
        lines.append(error["message"])
    else:
        data = result["data"]
        if result["operation"] != "runs":
            header = "Run " + _label(result["scope"].get("run_id"))
            if result["operation"] in {"gate", "check"} and type(data.get("run")) is dict and "close_state" in data["run"]:
                header += "  close=" + _label(data["run"]["close_state"])
            lines.append(header)
        if result["operation"] == "runs":
            run_tags = data.get("run_tags") or {}
            for item in data["items"]:
                run_id = item["run_id"]
                header = (
                    "Run " + _label(run_id)
                    + "  started=" + _label(item["started_at"])
                    + "  ended=" + _label(item["ended_at"])
                    + "  close=" + _label(item["close_state"])
                )
                if item["dropped_events"] or item["writer_errors"]:
                    header += ("  dropped=" + str(item["dropped_events"])
                               + "  writer_errors=" + str(item["writer_errors"]))
                lines.append(header)
                tags = run_tags.get(run_id)
                if tags:
                    parts = [
                        (key if _SIMPLE_TAG_KEY.match(key) else _label(key)) + "=" + _label(value)
                        for key, value in tags.items()
                    ]
                    lines.append("  Tags: " + " ".join(parts))
            if not data["items"]:
                lines.append("No recorded runs.")
            if data["has_more"]:
                lines.append("CUTOFF: more runs exist; continue with --cursor " + _label(data["next_cursor"]))
        elif result["operation"] == "check":
            lines.append("CHECK STATUS: " + data["status"].upper())
            lines.append("Integrity and availability check — not a verdict on answers.")
            lines.append("Stats: " + _activity(data["stats"]))
            for item in data["items"]:
                lines.append(
                    item["status"].upper() + ": " + item["id"]
                    + " applicable=" + str(item["applicable"])
                    + " observed=" + str(item["observed"])
                    + " failed=" + str(item["failed"])
                    + " unknown=" + str(item["unknown"])
                )
                for witness in item["witnesses"]:
                    lines.append("  " + witness["reason"] + " " + _label(witness["ids"]))
            if any(item["failed"] + item["unknown"] > len(item["witnesses"]) for item in data["items"]):
                lines.append("CUTOFF: witness detail omitted; full counts and status retained.")
        elif result["operation"] == "gate":
            if data.get("all_turns_skipped"):
                lines.append("Note: all recorded host turns were skipped (0 executed turn outcomes).")
            passed = {item["id"] for item in data["items"] if item["status"] == "pass"}
            if {"model", "host"} <= set(data["expectations"]["boundaries"]) and not {"coverage.model", "coverage.host"} <= passed:
                # Shown when the policy expects model and host coverage unless both are known to pass.
                lines.append("Host policy requires model and host coverage; MCP-only proxy evidence cannot establish this verdict.")
            for answer in data["answer_witnesses"]:
                ids = answer["ids"]
                lines.append("Answer decision " + _label(ids["source_event_id"]) +
                             " -> request " + _label(ids["request_event_id"]) + " at " + _label(ids["target_pointer"]))
                if ids["result_event_id"] is not None:
                    lines.append("  Selected result " + _label(ids["result_event_id"]))
                if ids["dispatch_event_id"] is not None:
                    lines.append("  Local dispatch " + _label(ids["dispatch_event_id"]))
                lines.append("  Origin=" + answer["origin"] + "; comparison=" + answer["status"] +
                             "; raw text_equal=" + _label(answer["text_equal"]) +
                             "; raw reason=" + _label(answer["comparison_reason"]))
                if answer["origin"] == "local" and ids["result_event_id"] is None:
                    lines.append("  No MCP result to compare (expected for this validated local origin).")
                lines.append("  Preparation=" + answer["preparation"] + "; byte counts=unknown.")
            for item in data["items"]:
                if item["status"] in {"fail", "unknown"}:
                    lines.append(item["status"].upper() + ": " + item["id"] +
                                 " failed=" + str(item["failed"]) + " unknown=" + str(item["unknown"]))
                    for witness in item["witnesses"]:
                        lines.append("  " + witness["reason"] + " " + _label(witness["ids"]))
            if data["answer_witnesses_omitted_count"] or data["excluded_omitted_count"] or any(item["witnesses_omitted"] for item in data["items"]):
                lines.append("CUTOFF: witness detail omitted; full counts and verdict retained.")
        elif result["operation"] == "diagnose":
            proxy_scope = is_proxy_coverage(data["run"]["coverage"])
            if proxy_scope:
                lines.append("MCP-only proxy coverage. Unattributed operations share the absence of recorded model and host selection.")
            lines.append("Recorded observations — not a whole-run verdict or proof of answer correctness.")
            lines.append("Events inspected: " + str(data["evaluated_events"]) + "; event limit: " + str(data["event_limit"]))
            if not data["diagnostics"]:
                lines.append("No diagnostic items in this bounded view; this does not establish complete capture.")
            for item in data["diagnostics"]:
                lines.extend([item["code"] + " at " + _label(item["location"]),
                              "  Observed: " + item["observed"]])
                if not (proxy_scope and item["code"] == "unattributed_operation"):
                    lines.append("  Try: " + item["hint"])
            for item in data["preparations"]:
                lines.append("Preparation " + _label(item["prepared_event_id"]) + " -> request " +
                             _label(item["request_event_id"]) + " at " + _label(item["target_pointer"]))
                if item["state"] == "matches":
                    lines.append("  Host declared preparation; prepared text matches submitted text.")
                elif item["state"] == "differs":
                    lines.append("  Host declared preparation; prepared text differs from submitted text.")
                else:
                    lines.append("  Preparation comparison unknown: " + _label(item["reason"]))
                lines.append("  Raw result text_equal=" + _label(item["raw_text_equal"]) + "; semantic equivalence not verified.")
            if data["events_remaining"] or data["diagnostics_omitted"] or data["preparations_omitted"]:
                lines.append("CUTOFF: more events or diagnostic items exist; select a turn or raise the bounded limit.")
        elif result["operation"] == "find_turns":
            if data.get("proxy_scope"):
                lines.append("MCP-only proxy coverage. This view has no recorded host turns.")
            for operation in data.get("proxy_operations", ()):
                lines.extend([
                    "Operation " + _label(operation["operation_id"]) + " " + _label(operation["method"]) +
                    " name=" + _label(operation["name"]) + " status=" + _label(operation["status"]),
                    "  Started=" + _label(operation["started_at"] or "unknown") +
                    " ended=" + _label(operation["ended_at"] or "unknown"),
                    "  Start event=" + _label(operation["start_event_id"]) +
                    " end event=" + _label(operation["end_event_id"]),
                ])
            for index, item in enumerate(data["items"], 1):
                turn = item["turn"]
                turn_header = ("Turn " + str(index) + " (page label) " + _label(turn["turn_id"]) +
                               "  started=" + _label(turn["started_at"]) + "  capture=" + _label(turn["capture_state"]))
                if turn.get("host_outcome") is not None:
                    turn_header += "  outcome=" + _label(turn["host_outcome"])
                if turn.get("dataset_item_id") is not None:
                    turn_header += "  dataset_item=" + _label(turn["dataset_item_id"])
                lines.append(turn_header)
                lines.append("  Counts " + _label(item["counts"]) + "  Flags " + _label(item["flags"]))
            if not data["items"] and not data.get("proxy_operations"):
                lines.append("No matching recorded turns.")
            if data["has_more"]:
                lines.append("CUTOFF: more turns exist; continue with --cursor " + _label(data["next_cursor"]))
        elif result["operation"] == "explain":
            turn = data["turn"]
            turn_header = "Turn " + _label(turn["turn_id"]) + "  capture=" + _label(turn["capture_state"])
            if turn.get("host_outcome") is not None:
                turn_header += "  outcome=" + _label(turn["host_outcome"])
            if turn.get("dataset_item_id") is not None:
                turn_header += "  dataset_item=" + _label(turn["dataset_item_id"])
            lines.append(turn_header)
            lines.append("Counts " + _label(data["counts"]) + "  Flags " + _label(data["flags"]))
            for index, call in enumerate(data["calls"], 1):
                # A detail view holds one call; label it with its overview position when that is known.
                number = index if data["detail"] is None else (call_numbers or {}).get(call["model_call_id"])
                lines.append("Model call " + ("" if number is None else str(number) + " ") + _label(call["model_call_id"])
                             + "  complete=" + _label(call["complete"]))
            detail = data["detail"]
            if detail is None:
                for ev in data.get("host_events", ()):
                    line = ("Host event " + _label(ev["event_id"]) + " " + _label(ev["kind"])
                            + " name=" + _label(ev["name"]) + " state=" + _label(ev["state"]))
                    for field in ("reason", "error_type", "unit", "value_type", "duration_ms"):
                        if ev.get(field) is not None:
                            line += " " + field + "=" + _label(ev[field])
                    if ev.get("rerun") is True:
                        line += " rerun=true"
                    if ev.get("payload_retained") and ev.get("payload_ref") is not None:
                        line += " payload_ref=" + _label(ev["payload_ref"])
                    lines.append(line)
                for op in data.get("unassigned_operations", ()):
                    lines.append(
                        "Unassigned operation " + _label(op["operation_id"]) + " " + _label(op["method"])
                        + " name=" + _label(op["name"]) + " status=" + _label(op["status"])
                    )
            else:
                for event in detail["events"]:
                    lines.append("  " + str(event["sequence"]) + " " + _label(event["kind"]) + " " + _label(event["event_id"]))
                for answer in detail["input_answers"]:
                    lines.append("  Answer at " + _label(answer["target_pointer"]) + " raw text_equal=" + _label(answer["text_equal"]) + " reason=" + _label(answer["comparison_reason"]))
                    lines.append("    Origin=" + answer["origin"] + " reason=" + _label(answer["origin_reason"]))
                    if answer["origin"] == "local" and answer.get("result_event_id") is None:
                        lines.append("    No MCP result to compare (expected for this validated local origin).")
                for link in detail["links"]:
                    lines.append("  " + _label(link["relation"]) + " " + _label(link["source_event_id"]) + " -> " + _label(link["target_event_id"]))
            lines.append("Use --model-call ID for call detail; doctor --turn ID explains recorded gaps and preparation."
                         if detail is None and data["calls"] else "Use doctor --turn ID to explain recorded gaps and preparation.")
        shown = set()
        for item in result["unknowns"]:
            line = "UNKNOWN: " + _label(item["code"]) + " " + _label(item["ids"])
            # Gate text prints each distinct line once; other views keep every entry, like the JSON.
            if result["operation"] != "gate" or line not in shown:
                shown.add(line)
                lines.append(line)
        for item in result["cutoffs"]:
            lines.append("CUTOFF: " + _label(item["code"]) + (" at " + _label(item["path"]) if item["path"] else ""))
        if any(result["diagnostics_omitted"].values()):
            lines.append("CUTOFF: additional reader diagnostics omitted " + _label(result["diagnostics_omitted"]))
    text = "\n".join(lines) + "\n"
    if len(text.encode("utf-8")) > max_output_bytes:
        notice = "CUTOFF: text byte budget reached; witness detail omitted.\n"
        budget = max(0, max_output_bytes - len(notice.encode("utf-8")))
        kept = []
        used = 0
        for line in lines:
            size = len((line + "\n").encode("utf-8"))
            if used + size > budget:
                break
            kept.append(line)
            used += size
        text = "\n".join(kept) + ("\n" if kept else "") + notice
        if len(text.encode("utf-8")) > max_output_bytes:
            text = notice.encode("utf-8")[:max_output_bytes].decode("utf-8", errors="ignore")
    return text
