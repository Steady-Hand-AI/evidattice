"""Installed JSON command line for the shared, read-only inspection functions."""
import argparse
import json
import sys

from . import __version__
from . import inspect
from ._inspect_common import (DEFAULT_OUTPUT_BYTES, MAX_OUTPUT_BYTES, RECORDING_ERROR_CODES,
                              InspectionError, encode, error_envelope, select_recording,
                              validate_id, validate_int, validate_path, validate_timeout)
from ._inspect_diagnostics import FORMAT as DIAGNOSTIC_FORMAT
from ._inspect_gate import _VALID_BOUNDARY_SETS
from ._inspect_query import _validate_params, _validate_sql
from ._inspect_text import render
from ._snapshot import _validate_output_target


_HELP = "See evidattice --help."
_INTRO = f"""Evidattice records Python tests, application behavior and MCP host activity in one schema 6 SQLite format.

Read closed or live WAL recordings with the CLI, Python readers or read-only SQLite:
  pytest
    https://github.com/Steady-Hand-AI/evidattice/blob/{__version__}/docs/agent-guide.md#record-a-test-with-pytest
  BehaviorRecorder
    https://github.com/Steady-Hand-AI/evidattice/blob/{__version__}/docs/agent-guide.md#record-typed-behavior-facts

For automation, pass an explicit schema 6 file to gate."""
_START = f"""Inspect a schema 6 recording
  evidattice demo                        write four example runs into one recording
  evidattice runs FILE --text            list recorded runs and tags
  evidattice gate FILE --text            the verdict: PASS, FAIL or UNKNOWN (exit 0, 2, 4)
  evidattice check FILE --text           integrity and coverage check (not a verdict)
  evidattice turns FILE --last --text    the last turn and its issue flags
  evidattice explain FILE --last --text  that turn in detail
  evidattice doctor FILE                 capture gaps and how to fix them
  evidattice doctor FILE --json          diagnostics for automation

Record
  evidattice proxy --record DIR/ -- SERVER_COMMAND ...   one MCP server, no code change
  from evidattice import AgentRecorder                    your own host

Agents
  evidattice mcp FILE                    read-only MCP server (needs evidattice[mcp])
  https://github.com/Steady-Hand-AI/evidattice/blob/{__version__}/docs/agent-setup.md

runs, check, turns, explain, doctor, payload, slice, sql, gate and snapshot
can select the newest recording from a directory and print its path on stderr.
runs, check, turns, explain, gate and doctor accept --json and --text (doctor defaults to text).
The MCP server needs one schema 6 file (closed or live WAL).
Use evidattice COMMAND --help for arguments, exit codes and an example."""
_GENERIC = "The command or its arguments are invalid; use evidattice --help for the supported syntax."
_EXITS = "Exit codes: 0 success; 1 invalid request; 3 unreadable, incompatible or incomplete-WAL recording."
_VERDICT_EXITS = ("Exit codes: 0 pass; 1 invalid request; 2 fail; 3 unreadable, incompatible or incomplete-WAL "
                  "recording; 4 unknown (including live open runs without contradictions).")
_DATABASE = ("Recording file, or a directory searched newest first. "
             "The selected file is named on stderr.")


def _long_options(parser):
    return sorted(option for action in parser._actions for option in action.option_strings
                  if option.startswith("--") and option != "--help")


def _action_name(action):
    """The name argparse puts in its messages: the option strings, else the metavar, else the destination."""
    if action.option_strings:
        return "/".join(action.option_strings)
    return action.metavar if isinstance(action.metavar, str) else action.dest


def _usage_message(parser, message):
    """Build a fixed-category message from this parser's own names; argument values are never echoed."""
    actions = {_action_name(action): action for action in parser._actions}
    if message.startswith("the following arguments are required: "):
        names = message.split(": ", 1)[1]
        if names == "command":
            return "A command is required. Commands: " + ", ".join(parser.command_names) + ". " + _HELP
        return "Missing required argument: " + names + ". See " + parser.prog + " --help."
    if message.startswith("one of the arguments ") and message.endswith(" is required"):
        names = message[len("one of the arguments "):-len(" is required")]
        return "One of these arguments is required: " + names + ". See " + parser.prog + " --help."
    if message.startswith("argument "):
        name = message[len("argument "):].split(": ", 1)[0]
        rest = message[len("argument ") + len(name) + 2:]
        action = actions.get(name)
        if action is not None and rest.startswith("invalid choice"):
            if name == "command":
                return "Unknown command. Commands: " + ", ".join(parser.command_names) + ". " + _HELP
            return ("Invalid choice for " + name + ". Choose from: " + ", ".join(map(str, action.choices))
                    + ". See " + parser.prog + " --help.")
        if action is not None and rest.startswith("not allowed with argument "):
            other = rest[len("not allowed with argument "):]
            if other in actions:
                return "Use only one of: " + name + ", " + other + ". See " + parser.prog + " --help."
        if action is not None:
            return "Invalid or missing value for " + name + ". See " + parser.prog + " --help."
    return _GENERIC


class Parser(argparse.ArgumentParser):
    command_names = ()

    def error(self, message):
        if self.prog == "evidattice gate":
            raise InspectionError("invalid_request", "invalid_cli", "Use evidattice gate FILE, optionally with --expect model,host,mcp --min-answer-occurrences 1; see evidattice gate --help.")
        try:
            text = _usage_message(self, message)
        except Exception:
            # Wording the error is a convenience; it must never replace the invalid_cli result.
            text = _GENERIC
        raise InspectionError("invalid_request", "invalid_cli", text)


def _common(parser):
    parser.add_argument("--max-output-bytes", type=int, default=DEFAULT_OUTPUT_BYTES,
                        help="Maximum output size in UTF-8 bytes (1024 to 1048576; default 65536).")
    parser.add_argument("--no-content", action="store_true", help="Do not return retained payload content.")


def _timeout(parser):
    parser.add_argument("--timeout", type=float, default=10.0,
                        help="Deadline in seconds for each read (default 10, at most 30).")


def _run_options(parser):
    _common(parser)
    parser.add_argument("--run", help="Run ID from evidattice runs; defaults to the latest recorded run.")
    _timeout(parser)


def _format_options(parser, *, json_help, text_help):
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--json", action="store_true", help=json_help)
    group.add_argument("--text", action="store_true", help=text_help)


def _parser():
    parser = Parser(prog="evidattice", description=_INTRO,
                    formatter_class=argparse.RawDescriptionHelpFormatter, epilog=_START)
    parser.add_argument("--version", action="version", version="evidattice " + __version__)
    commands = parser.add_subparsers(dest="command", required=True, parser_class=Parser)
    raw = argparse.RawDescriptionHelpFormatter

    def add(name, summary, exits, example):
        return commands.add_parser(name, help=summary, description=summary, formatter_class=raw,
                                   epilog=exits + "\nExample: evidattice " + name + " " + example)

    runs = add("runs", "List the runs in a recording.", _EXITS, "FILE")
    runs.add_argument("database", help=_DATABASE)
    _common(runs)
    runs.add_argument("--limit", type=int, default=50, help="Maximum number of runs per page (1 to 200; default 50).")
    runs.add_argument("--cursor", help="Continue from the next_cursor of a previous result.")
    _format_options(runs,
                    json_help="Emit the JSON envelope (the default).",
                    text_help="Render readable run summaries and environment tags.")
    _timeout(runs)
    check = add("check", "Check integrity and evidence availability; not a verdict on answers.", _VERDICT_EXITS,
                "FILE --expect model,host,mcp")
    check.add_argument("database", help=_DATABASE)
    _run_options(check)
    check.add_argument("--expect", help="Comma-separated boundaries that must be covered: model, host, mcp.")
    _format_options(check,
                    json_help="Emit the JSON envelope (the default).",
                    text_help="Render readable check status, stats and witnesses.")
    turns = add("turns", "List turns with their issue flags.", _EXITS, "FILE --last --text")
    turns.add_argument("database", help=_DATABASE)
    _run_options(turns)
    turns.add_argument("--limit", type=int, default=50, help="Maximum number of turns per page (1 to 200; default 50).")
    turns.add_argument("--cursor", help="Continue from the next_cursor of a previous result of the same query.")
    _format_options(turns,
                    json_help="Emit the JSON envelope (the default).",
                    text_help="Render readable labels and machine IDs.")
    turns.add_argument("--last", action="store_true", help="Select the latest matching recorded turn.")
    for name, text in (("condition-key", "Only turns with this exact condition key."),
                       ("host-outcome", "Only turns with this host outcome: returned, error, cancelled, passed, failed, skipped or rerun."),
                       ("capture-state", "Only turns with this capture state: complete, partial or unknown.")):
        turns.add_argument("--" + name, help=text)
    for name, text in (("tool-error", "a tool, protocol, transport, timeout or local error"),
                       ("text-mismatch", "a submitted answer whose text differs from its tool result"),
                       ("unattributed-operation", "a tools/call with no recorded link to a model decision"),
                       ("forwarded-change", "forwarded arguments that the host changed")):
        turns.add_argument("--" + name, choices=("true", "false"),
                           help="true keeps turns with " + text + "; false keeps turns without.")
    explain = add("explain", "Show one turn, or one model call in detail.", _EXITS, "FILE --last --text")
    explain.add_argument("database", help=_DATABASE)
    selection = explain.add_mutually_exclusive_group(required=True)
    selection.add_argument("--turn", help="Turn ID from evidattice turns.")
    selection.add_argument("--last", action="store_true", help="Select the latest recorded turn in the selected run.")
    explain.add_argument("--model-call", help="Model call ID from the turn overview; shows that call in detail.")
    _format_options(explain,
                    json_help="Emit the JSON envelope (the default).",
                    text_help="Render a readable view instead of JSON.")
    _run_options(explain)
    doctor = add("doctor", "List capture gaps and how to fix them; not a verdict.", _EXITS,
                 "FILE")
    doctor.add_argument("database", help=_DATABASE)
    _run_options(doctor)
    doctor.add_argument("--limit", type=int, default=50,
                        help="Maximum number of events inspected and diagnostics shown (1 to 200; default 50).")
    _format_options(doctor,
                    json_help="Emit the mfr.diagnose/1 JSON envelope. The default is text.",
                    text_help="Render readable diagnostics text (the default).")
    selection = doctor.add_mutually_exclusive_group()
    selection.add_argument("--turn", help="Limit the report to this turn ID.")
    selection.add_argument("--last", action="store_true", help="Limit the report to the latest recorded turn.")
    payload = add("payload", "Read the retained content of one artifact.", _EXITS, "FILE ARTIFACT_ID")
    payload.add_argument("database", help=_DATABASE)
    payload.add_argument("artifact_id", help="Artifact ID, such as a payload_ref from evidattice explain.")
    payload.add_argument("--offset", type=int, default=0, help="Byte offset into the retained text (default 0).")
    payload.add_argument("--max-bytes", type=int, default=4096,
                         help="Maximum number of UTF-8 bytes returned (4 to 65536; default 4096).")
    _run_options(payload)
    graph = add("slice", "Trace everything behind one model request.", _EXITS, "FILE REQUEST_EVENT_ID")
    graph.add_argument("database", help=_DATABASE)
    graph.add_argument("request_event_id", help="Model request event ID from evidattice explain (request_event_ids).")
    graph.add_argument("--limit", type=int, default=1000,
                       help="Maximum number of records gathered (1 to 1000; default 1000).")
    graph.add_argument("--max-depth", type=int, default=12,
                       help="Maximum number of link steps followed back (0 to 12; default 12).")
    _run_options(graph)
    query = add("sql", "Run one read-only SELECT or WITH query.", _EXITS, 'FILE "SELECT COUNT(*) FROM events"')
    query.add_argument("database", help=_DATABASE)
    query.add_argument("sql", help="One read-only SELECT or WITH statement.")
    query.add_argument("--params", help="JSON array or object of bound parameters.")
    query.add_argument("--limit", type=int, default=200, help="Maximum number of rows (1 to 1000; default 200).")
    _timeout(query)
    _common(query)
    commands.add_parser("schema", help="Print the inspection schema as JSON.", formatter_class=raw,
                        description="Print the inspection schema as JSON. No recording is needed.\n"
                                    "Covers all installed Python readers, limits, exit codes and gate profiles.\n"
                                    "Use evidattice COMMAND --help for CLI options and MCP tools/list for tool arguments.",
                        epilog="Exit codes: 0 success, 1 invalid request.\nExample: evidattice schema")
    copy = add("snapshot", "Copy a recording, even an open one, into a portable file.", _EXITS, "FILE OUTPUT")
    copy.add_argument("database", help=_DATABASE + " The source may still be open.")
    copy.add_argument("output", help="Destination file path; must not exist unless --overwrite is given.")
    copy.add_argument("--overwrite", action="store_true",
                      help="Atomically replace an existing closed Evidattice schema 6 recording.")
    _timeout(copy)
    gate = add("gate", "Give the verdict for a run: PASS, FAIL or UNKNOWN.", _VERDICT_EXITS, "FILE --text")
    gate.description += ("\nCLI, MCP and Python inspect.gate infer expect and min_activity from the\n"
                         "recording's producers when omitted (host+model: 1 model response with\n"
                         "0 tool decisions or 1 answer occurrence when tool decisions exist;\n"
                         "mcp-only proxy: 1 tool call; host-only behavior/pytest: 1 turn).\n"
                         "Custom minima need a positive count; model policies require one beyond turns.\n"
                         "Live open WAL runs without contradictions return UNKNOWN (exit 4).")
    gate.add_argument("database", help=_DATABASE)
    gate.add_argument("--run", help="Run ID from evidattice runs; defaults to the latest recorded run.")
    gate.add_argument("--answers", choices=("all", "mcp"), default="all", help="Compare all answers by default; mcp excludes only validated local comparisons.")
    _format_options(gate,
                    json_help="Emit the JSON envelope (the default).",
                    text_help="Render the completed verdict, scope and bounded evidence witnesses.")
    gate.add_argument("--expect", help="Comma-separated boundaries that must be covered: model, host, mcp (inferred from recording when omitted).")
    for name in ("turns", "model-requests", "model-responses", "decisions", "tool-calls", "answer-occurrences"):
        gate.add_argument("--min-" + name, type=int,
                          help="Require at least this many " + name.replace("-", " ") + ".")
    _timeout(gate)
    gate.add_argument("--max-output-bytes", type=int, default=DEFAULT_OUTPUT_BYTES,
                      help="Maximum output size in UTF-8 bytes (1024 to 1048576; default 65536).")
    mcp = add("mcp", "Serve one recording to an MCP client, read-only.",
              "Exit codes: 0 after the client disconnects; 1 the MCP extra is not installed; 3 the recording is "
              "missing, unreadable, or incompatible.", "FILE")
    mcp.add_argument("database", help="One schema 6 recording file (closed or live WAL) to serve.")
    mcp.add_argument("--allow-content", action="store_true", help="Enable explicit retained-payload reads; other tools still omit bodies.")
    commands.add_parser("proxy", help="Record one stdio MCP server by wrapping its launch command.")
    commands.add_parser("demo", help="Write four example runs into one recording and print how to inspect them.")
    parser.command_names = tuple(commands.choices)
    parser.subcommands = commands.choices
    return parser


def _operation(command):
    return {"turns": "find_turns", "sql": "query", "doctor": "diagnose"}.get(command, command if command in {
        "check", "explain", "payload", "slice", "runs", "schema", "snapshot", "gate", "mcp"} else "schema")


def _expect(value):
    if value is None:
        return None
    items = value.split(",")
    if len(items) != len(set(items)) or any(item not in {"model", "host", "mcp"} for item in items):
        raise InspectionError("invalid_request", "invalid_expect", "Expect requires a nonempty comma-separated list of distinct model, host or mcp boundaries.")
    return items


def _params(value):
    if value is None:
        return None

    def nonfinite(value):
        raise ValueError("nonfinite")

    try:
        result = json.loads(value, parse_constant=nonfinite)
    except (ValueError, RecursionError):
        raise InspectionError("invalid_request", "invalid_params", "SQL parameters must be a valid JSON array or object.") from None
    if type(result) not in (list, dict):
        raise InspectionError("invalid_request", "invalid_params", "SQL parameters must be a JSON array or object.")
    return result


def _filters(args):
    result = {}
    for name in ("condition_key", "host_outcome", "capture_state"):
        value = getattr(args, name)
        if value is not None:
            validate_id(value, name)
            if name == "capture_state" and value not in {"complete", "partial", "unknown"}:
                raise InspectionError("invalid_request", "invalid_filters", "capture_state must be complete, partial or unknown.")
            result[name] = value
    for name in ("tool_error", "text_mismatch", "unattributed_operation", "forwarded_change"):
        value = getattr(args, name)
        if value is not None:
            result[name] = value == "true"
    return result


def _is_text_mode(args):
    return args is not None and (getattr(args, "text", False) or (args.command == "doctor" and not args.json))


def _read_budget(args):
    budget = args.max_output_bytes
    if _is_text_mode(args):
        return max(budget, DEFAULT_OUTPUT_BYTES)
    return budget


def _validate_args(args):
    if args.command == "schema":
        return
    if args.command == "snapshot":
        validate_timeout(args.timeout)
        validate_path(args.database)
        _validate_output_target(args.output)
        return
    validate_int(args.max_output_bytes, 1024, MAX_OUTPUT_BYTES, "max_output_bytes")
    validate_timeout(args.timeout)
    validate_path(args.database)
    if args.command == "runs":
        validate_int(args.limit, 1, 200, "limit")
        return
    if args.command == "sql":
        validate_int(args.limit, 1, 1000, "limit")
        _validate_sql(args.sql)
        _validate_params(_params(args.params))
        if args.no_content:
            raise InspectionError("content_disabled", "no_content",
                                  "Explicit content access is disabled by this output policy.")
        return
    if args.command == "gate":
        if args.run is not None:
            validate_id(args.run, "run_id")
        expect = _expect(args.expect)
        if expect is not None and frozenset(expect) not in _VALID_BOUNDARY_SETS:
            raise InspectionError(
                "invalid_request", "invalid_expect",
                "gate requires distinct expected boundaries forming a valid profile "
                "(model+host[+mcp], mcp, or host). Omit expect to infer from the recording.",
            )
        names = ("turns", "model_requests", "model_responses", "decisions", "tool_calls", "answer_occurrences")
        minima = {name: getattr(args, "min_" + name) for name in names if getattr(args, "min_" + name) is not None}
        if minima:
            for value in minima.values():
                validate_int(value, 0, 2**63 - 1, "min_activity")
            if not any(value > 0 for value in minima.values()):
                raise InspectionError("invalid_request", "invalid_activity",
                                      "At least one activity minimum must be positive.")
            if expect is not None and "model" in expect and not any(value > 0 for name, value in minima.items() if name != "turns"):
                raise InspectionError("invalid_request", "invalid_activity",
                                      "At least one non-turn activity minimum must be positive; for example --min-answer-occurrences 1.")
        return
    if args.run is not None:
        validate_id(args.run, "run_id")
    if args.command == "turns":
        validate_int(args.limit, 1, 200, "limit")
        if args.last and args.cursor is not None:
            raise InspectionError("invalid_request", "invalid_last", "--last cannot be combined with --cursor.")
        _filters(args)
    elif args.command == "check":
        _expect(args.expect)
    elif args.command == "explain":
        if args.turn is not None:
            validate_id(args.turn, "turn_id")
        if args.model_call is not None:
            validate_id(args.model_call, "model_call_id")
    elif args.command == "doctor":
        validate_int(args.limit, 1, 200, "limit")
        if args.turn is not None:
            validate_id(args.turn, "turn_id")
    elif args.command == "payload":
        validate_id(args.artifact_id, "artifact_id")
        validate_int(args.offset, 0, 2 ** 63 - 1, "offset")
        validate_int(args.max_bytes, 4, 65_536, "max_bytes")
        if args.no_content:
            raise InspectionError("content_disabled", "no_content",
                                  "Explicit content access is disabled by this output policy.")
    elif args.command == "slice":
        validate_id(args.request_event_id, "request_event_id")
        validate_int(args.limit, 1, 1000, "limit")
        validate_int(args.max_depth, 0, 12, "max_depth")


def _scoped(args, run_id):
    common = {"max_output_bytes": _read_budget(args), "no_content": args.no_content, "timeout": args.timeout}
    if args.command == "check":
        return inspect.check(args.database, run_id, _expect(args.expect), **common)
    if args.command == "turns":
        return inspect.find_turns(args.database, run_id, filters=_filters(args),
                                  limit=args.limit, cursor=args.cursor, last=args.last, _text=args.text, **common)
    if args.command == "explain":
        return inspect.explain(args.database, run_id, args.turn, args.model_call, **common)
    if args.command == "doctor":
        turn_id = args.turn
        if args.last:
            selected = inspect.find_turns(args.database, run_id, last=True, **common)
            if not selected["ok"]:
                selected["operation"] = "diagnose"
                return selected
            if not selected["data"]["items"]:
                return error_envelope("diagnose", "unknown_turn", "no_turns", "The selected run has no recorded turns.")
            run_id = selected["scope"]["run_id"]
            turn_id = selected["data"]["items"][0]["turn"]["turn_id"]
        return inspect.diagnose(args.database, run_id, turn_id=turn_id, limit=args.limit, **common)
    if args.command == "payload":
        return inspect.payload(args.database, run_id, args.artifact_id, args.offset, args.max_bytes, **common)
    return inspect.slice(args.database, run_id, args.request_event_id, limit=args.limit,
                         max_depth=args.max_depth, **common)


def _select_recording(database):
    """Choose one direct regular database from a CLI directory argument."""
    return select_recording(database)


def _dispatch(args):
    if args.command == "schema":
        return inspect.schema()
    if args.command == "snapshot":
        return inspect.snapshot(args.database, args.output, timeout=args.timeout, overwrite=args.overwrite)
    if args.command == "gate":
        names = ("turns", "model_requests", "model_responses", "decisions", "tool_calls", "answer_occurrences")
        minima = {name: getattr(args, "min_" + name) for name in names if getattr(args, "min_" + name) is not None}
        return inspect.gate(args.database, args.run, expect=_expect(args.expect),
                            min_activity=minima or None,
                            answers=args.answers, timeout=args.timeout, max_output_bytes=_read_budget(args))
    common = {"max_output_bytes": _read_budget(args), "no_content": args.no_content}
    if args.command == "runs":
        return inspect.runs(args.database, limit=args.limit, cursor=args.cursor, timeout=args.timeout,
                            _text=args.text, **common)
    if args.command == "sql":
        return inspect.query(args.database, args.sql, _params(args.params), limit=args.limit,
                             timeout=args.timeout, **common)
    if args.command == "payload" and args.no_content:
        return error_envelope("payload", "content_disabled", "no_content", "Explicit content access is disabled by this output policy.")
    return _scoped(args, args.run)


def exit_status(result):
    if not result["ok"]:
        return 3 if result["error"]["code"] in RECORDING_ERROR_CODES else 1
    if result["operation"] == "gate":
        data = result["data"]
        if data.get("status") == "fail":
            return 2
        return 0 if data.get("status") == "pass" and data.get("evaluation_complete") is True else 4
    if result["operation"] == "check":
        return {"fail": 2, "unknown": 4}.get(result["data"]["status"], 0)
    return 0


def _call_numbers(args, result):
    """Overview positions of a turn's model calls, so a detail view keeps the overview's labels."""
    if args.command != "explain" or args.model_call is None or not result["ok"]:
        return None
    try:
        # The optional label uses one more bounded read with its own deadline.
        overview = inspect.explain(args.database, result["scope"]["run_id"], result["data"]["turn"]["turn_id"],
                                   max_output_bytes=_read_budget(args), no_content=True, timeout=args.timeout)
    except InspectionError as error:
        if error.code == "incompatible_schema":
            raise
        return None
    if not overview["ok"]:
        failure = overview["error"]
        if failure["code"] == "incompatible_schema":
            raise InspectionError(failure["code"], failure["reason"], failure["message"])
        return None
    return {call["model_call_id"]: index for index, call in enumerate(overview["data"]["calls"], 1)}


def main():
    """Emit one result; expected errors never include arbitrary parser input."""
    arguments = sys.argv[1:]
    if not arguments:
        sys.stdout.write(_INTRO + "\n\n" + _START + "\n")
        return 0
    if arguments[0] == "proxy":
        # This transport owns stdout even for configuration failures and help.
        from ._proxy import main as proxy_main
        return proxy_main(arguments[1:])
    if arguments[0] == "demo":
        from .demo import main as demo_main
        return demo_main(arguments[1:], prog="evidattice demo")
    operation = _operation(arguments[0])
    args = None
    selected_path = None
    call_numbers = None
    try:
        try:
            parser = _parser()
            args, extra = parser.parse_known_args(arguments)
            if extra:
                # List the selected command's own options; the unrecognized text is not echoed.
                selected = parser.subcommands[args.command]
                options = _long_options(selected)
                args = None  # a usage error is reported as JSON, exactly as when parsing itself fails
                raise InspectionError("invalid_request", "invalid_cli",
                                      "Unrecognized argument. " + selected.prog
                                      + (" accepts: " + ", ".join(options) if options else " takes no options")
                                      + ". See " + selected.prog + " --help.")
            if args.command == "mcp":
                from ._mcp_inspect import serve
                serve(args.database, allow_content=args.allow_content)
                return 0
            _validate_args(args)
            if hasattr(args, "database"):
                selected_path = _select_recording(args.database)
                if selected_path is not None:
                    args.database = str(selected_path)
                    if not _is_text_mode(args):
                        sys.stderr.write("Selected recording: " + json.dumps(args.database) + "\n")
            result = _dispatch(args)
            if getattr(args, "text", False):
                call_numbers = _call_numbers(args, result)
        except (InspectionError, argparse.ArgumentError) as error:
            if isinstance(error, InspectionError):
                result = error_envelope(operation, error.code, error.reason, error.message)
            else:
                result = error_envelope(operation, "invalid_request", "invalid_cli", "The command arguments are invalid; use evidattice --help.")
        if operation == "mcp":
            sys.stderr.write(result["error"]["message"] + "\n")
            return exit_status(result)
        if operation == "diagnose":
            result["format"] = DIAGNOSTIC_FORMAT
        as_text = _is_text_mode(args)
        if as_text:
            budget = args.max_output_bytes
            if not 1024 <= budget <= MAX_OUTPUT_BYTES:
                # Selection can fail before validation. Never truncate the limit error with the rejected budget.
                result = error_envelope(operation, "invalid_request", "invalid_max_output_bytes",
                                        f"--max-output-bytes must be an integer from 1024 to {MAX_OUTPUT_BYTES}.")
                budget = DEFAULT_OUTPUT_BYTES
            sys.stdout.write(render(result, budget, selected_path=selected_path,
                                    call_numbers=call_numbers))
        else:
            serialized = encode(result).decode("utf-8")
            sys.stdout.write(serialized + "\n")
        return exit_status(result)
    except KeyboardInterrupt:
        return 130
