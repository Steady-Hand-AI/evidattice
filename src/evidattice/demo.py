"""Generate four credential-free demo runs in one portable SQLite recording."""

import argparse
import os
from pathlib import Path
import shlex
import sys

from . import Recorder, __version__
from ._storage import resolve_recording_path


_COVERAGE = {
    "producers": {"model": "demo.model", "host": "demo.host", "mcp": "demo.mcp"},
    "model_complete": True,
}


def _accepted(receipt):
    if receipt.status != "accepted":
        raise RuntimeError(f"Synthetic observation unavailable: {receipt.reason}")
    return receipt


def _observe(recorder, kind, payload, **facts):
    return _accepted(recorder.observe(kind, scope=recorder.capture_scope(), payload=payload, facts=facts))


def _decision(recorder, name):
    request = _observe(recorder, "model.request", {"messages": []}, messages=[])
    decision = _observe(recorder, "model.tool_call", {}, name=name, model_call_id=request.model_call_id)
    _observe(recorder, "model.response", {}, model_call_id=request.model_call_id)
    return decision


def _submit(recorder, decision, result_id, text):
    message = {"role": "tool", "content": text}
    binding = {"pointer": "/content", "decision_event_id": decision.event_id,
               "result_event_id": result_id, "text_paths": [""]}
    request = _observe(recorder, "model.request", {"messages": [message]}, messages=[{"bindings": [binding]}])
    _observe(recorder, "model.response", {}, model_call_id=request.model_call_id)


def _has_control(text):
    return any(ord(char) < 32 or 127 <= ord(char) < 160 for char in text)


def _record(path, case, *, mode):
    recorder = Recorder(
        path,
        capture="content",
        coverage=_COVERAGE,
        comparisons=case != "incomplete",
        environment={"demo_case": case},
        mode=mode,
    )
    run_id = recorder.capture_scope().run_id
    try:
        with recorder.turn("Synthetic MCP answer") as turn:
            _accepted(turn.receipt)
            decision = _decision(recorder, "answer")
            start = _accepted(recorder.start_operation(
                scope=recorder.capture_scope(), client_id="demo", method="tools/call", name="answer",
                arguments={}, decision_id=decision.decision_id, link_basis="propagated",
            ))
            result = _accepted(recorder.finish_operation(start.ticket, status="ok", result="42", text_paths=[""]))
            _submit(recorder, decision, result.event_id, "43" if case == "mutated" else "42")
        if case == "mixed":
            with recorder.turn("Synthetic local answer") as turn:
                _accepted(turn.receipt)
                decision = _decision(recorder, "local_answer")
                with recorder.dispatch(action="local", name="local_answer", arguments={},
                                       decision_event_ids=[decision.event_id]) as dispatch:
                    _accepted(dispatch.receipt)
                    _observe(recorder, "host.tool_result", "local value", text_paths=[""])
                _submit(recorder, decision, None, "local value")
    finally:
        closed = recorder.close()
    if not closed.writer_stopped or not closed.portable:
        raise RuntimeError(f"Synthetic recording did not close portably: {closed.reason}")
    return run_id


def _resolve_target(parser, args):
    if args.output is not None:
        raw = os.fspath(args.output)
        if not raw or _has_control(raw):
            parser.error("Choose an --output file or directory path without control characters.")
        try:
            candidate = Path(raw)
            separators = (os.sep,) if os.altsep is None else (os.sep, os.altsep)
            is_dir_form = (not candidate.is_symlink() and candidate.is_dir()) or raw.endswith(separators)
            if is_dir_form:
                if candidate.is_symlink():
                    raise FileExistsError("The recording destination cannot be a symbolic link")
                ancestor = candidate.resolve(strict=True) if candidate.is_dir() else candidate.parent.resolve(strict=True)
                if not ancestor.is_dir() or _has_control(str(ancestor)):
                    parser.error("Choose an --output directory in an existing parent without control characters.")
                resolved = resolve_recording_path(raw, default_name="evidattice-demo.sqlite")
                return resolved.parent.resolve(strict=True) / resolved.name
            parent = candidate.parent.resolve(strict=True)
            if not parent.is_dir() or _has_control(str(parent)) or not candidate.name:
                parser.error("The parent directory for --output must already exist without control characters.")
            return parent / candidate.name
        except FileExistsError:
            raise
        except (OSError, RuntimeError, ValueError):
            parser.error("Choose an --output file or directory in an existing parent without control characters.")
    if args.output_dir is not None:
        if _has_control(str(args.output_dir)):
            parser.error("Choose an existing output directory without control characters in its path.")
        try:
            parent = args.output_dir.resolve(strict=True)
            if not parent.is_dir() or _has_control(str(parent)):
                parser.error("Choose an existing output directory without control characters in its path.")
            return parent / "evidattice-demo.sqlite"
        except (OSError, RuntimeError):
            parser.error("Choose an existing output directory without control characters in its path.")
    try:
        parent = Path.cwd().resolve(strict=True)
        if not parent.is_dir() or _has_control(str(parent)):
            parser.error("Current working directory is unavailable or contains control characters.")
        return parent / "evidattice-demo.sqlite"
    except (OSError, RuntimeError):
        parser.error("Current working directory is unavailable.")


def main(argv=None, prog=None):
    parser = argparse.ArgumentParser(
        prog=prog, description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Exit codes: 0 success, 1 recording failure, 2 invalid arguments or output destination.\n"
               "Example: evidattice demo --output-dir .",
    )
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument("--output",
                             help="File or directory path for the single portable demo recording.")
    destination.add_argument("--output-dir", type=Path,
                             help="Existing directory for evidattice-demo.sqlite.")
    args = parser.parse_args(argv)
    try:
        target = _resolve_target(parser, args)
    except FileExistsError as error:
        sys.stderr.write(f"evidattice demo: could not write recording: {error}\n")
        return 1

    record_order = ("mutated", "incomplete", "mixed", "faithful")
    run_ids = {}
    try:
        for index, case in enumerate(record_order):
            run_ids[case] = _record(target, case, mode="overwrite" if index == 0 else "append")
    except (OSError, FileExistsError, RuntimeError) as error:
        sys.stderr.write(f"evidattice demo: could not write recording: {error}\n")
        return 1

    cases = (("faithful", "PASS", 0), ("mutated", "FAIL", 2), ("incomplete", "UNKNOWN", 4), ("mixed", "UNKNOWN", 4))
    print("Synthetic controlled observations. No provider or credentials are used.")
    print("Recording: " + shlex.quote(str(target)))
    print("The mutated fixture changes submitted text from 42 to 43. The incomplete fixture disables comparisons.")
    print("The synthetic mixed fixture leaves its local answer unlinked (UNKNOWN by default, PASS with --answers mcp); "
          "AgentRecorder attempt.call verifies text-comparable local tool answers automatically (PASS).")
    print(f"Launched with uvx? Put this before each command: uvx --from evidattice=={__version__}")
    for case, status, exit_code in cases:
        command = ["evidattice", "gate", str(target), "--run", run_ids[case], "--text"]
        print(f"\n{case}: expected {status} (exit {exit_code})")
        print(shlex.join(command))
        if case == "mixed":
            print("mixed, comparing MCP answers only: expected PASS (exit 0), one local answer left out")
            print(shlex.join([*command, "--answers", "mcp"]))
    mutated_id = run_ids["mutated"]
    print("\nSee why the mutated run fails:")
    print(shlex.join(["evidattice", "turns", str(target), "--run", mutated_id, "--last", "--text"]))
    print(shlex.join(["evidattice", "explain", str(target), "--run", mutated_id, "--last", "--text"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
