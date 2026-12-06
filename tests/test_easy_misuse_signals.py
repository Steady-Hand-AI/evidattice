"""Acceptance: host-integration mistakes are visible and never change native work.

Reviewer-prepared checks for the facade's silent-failure cases. They use only
the installed public API and the standard logging module.
"""
import logging
import sys

import pytest
from pytest_check import check

from evidattice.easy import AgentRecorder, IntegrationError

if sys.flags.optimize:
    raise RuntimeError("Acceptance checks must not run with Python assertions disabled.")

PROMPT = "PROMPT_SENTINEL_7f3a"
BODY = "BODY_SENTINEL_91c2"
LEAF = "PATH_SENTINEL_55d0"
NATIVE = {"content": "native"}


def misuse_records(records, reason):
    """Library records at WARNING or above that name one fixed integration reason."""
    return [record for record in records
            if record.name.split(".")[0] == "evidattice"
            and record.levelno >= logging.WARNING
            and reason in record.getMessage()]


def library_warnings(records):
    return [record for record in records
            if record.name.split(".")[0] == "evidattice" and record.levelno >= logging.WARNING]


def host_flow(rec, *, repeats, use_turn):
    """The ordinary host sequence; returns what the host received from each native call."""
    received = []
    conversation = rec.conversation("chat")
    for _ in range(repeats):
        if use_turn:
            with conversation.turn(PROMPT):
                with conversation.model_call({"messages": [{"role": "user", "content": BODY}]}) as call:
                    received.append(call.done(dict(NATIVE)))
        else:
            with conversation.model_call({"messages": [{"role": "user", "content": BODY}]}) as call:
                received.append(call.done(dict(NATIVE)))
    return received


def assert_no_host_text(records):
    for record in records:
        rendered = record.getMessage() + repr(record.args) + repr(getattr(record, "exc_text", None))
        for sentinel in (PROMPT, BODY, LEAF):
            check.is_not_in(sentinel, rendered,
                            msg="Log records carry fixed categories only: no prompt, payload or path text.")


def test_control_helper_counts_only_library_warnings_for_the_named_reason(caplog):
    """Sensitivity control: a wrong count, level, logger or reason is rejected."""
    caplog.set_level(logging.DEBUG, logger="evidattice")
    logging.getLogger("evidattice.easy").warning("integration_misuse reason=turn_required")
    logging.getLogger("evidattice.easy").info("integration_misuse reason=turn_required")
    logging.getLogger("unrelated.library").warning("turn_required")
    logging.getLogger("evidattice.easy").warning("integration_misuse reason=already_started")
    assert len(misuse_records(caplog.records, "turn_required")) == 1
    assert len(misuse_records(caplog.records, "conversation_unavailable")) == 0
    assert len(library_warnings(caplog.records)) == 2


def test_never_started_recorder_warns_once_and_leaves_host_work_alone(tmp_path, caplog):
    """AR-EZ-01: forgetting start() is visible once; the host is otherwise untouched."""
    caplog.set_level(logging.DEBUG, logger="evidattice")
    path = tmp_path / f"never-started-{LEAF}.sqlite"
    rec = AgentRecorder(path)  # start() deliberately omitted
    received = host_flow(rec, repeats=3, use_turn=True)
    closed = rec.close()

    check.equal(received, [NATIVE] * 3, msg="Native results reach the host unchanged when recording never started.")
    check.is_none(closed, msg="Closing a recorder that never started reports no recording.")
    check.is_false(path.exists(), msg="A recorder that never started creates no file.")
    reasons = {note["reason"] for note in rec.diagnostics}
    check.is_in("conversation_unavailable", reasons,
                msg="The local diagnostics keep naming the unavailable conversation.")
    check.equal(len(misuse_records(caplog.records, "conversation_unavailable")), 1,
                msg="A recorder that was never started must say so exactly once at WARNING, "
                    "naming conversation_unavailable, however many calls follow.")
    for reason in reasons:
        check.less_equal(len(misuse_records(caplog.records, reason)), 1,
                         msg=f"Reason {reason} is reported at most once per recorder.")
    assert_no_host_text(caplog.records)


def test_model_call_outside_turn_warns_once_per_recorder(tmp_path, caplog):
    """AR-EZ-02: a model call outside a turn is visible once; counting continues locally."""
    caplog.set_level(logging.DEBUG, logger="evidattice")
    rec = AgentRecorder(tmp_path / f"outside-turn-{LEAF}.sqlite")
    rec.start()
    received = host_flow(rec, repeats=3, use_turn=False)
    closed = rec.close()

    check.equal(received, [NATIVE] * 3, msg="Native results reach the host unchanged outside a turn.")
    check.is_true(closed is not None and closed.writer_stopped and closed.portable,
                  msg="The recorder still closes its own file normally.")
    counts = {note["reason"]: note["count"] for note in rec.diagnostics}
    check.equal(counts.get("turn_required"), 3, msg="Local diagnostics count every occurrence.")
    check.equal(len(misuse_records(caplog.records, "turn_required")), 1,
                msg="Three model calls outside a turn must produce exactly one WARNING naming turn_required.")
    assert_no_host_text(caplog.records)


def test_strict_mode_still_raises_outside_turn(tmp_path):
    """AR-EZ-03 (preservation): strict integration checks keep raising."""
    rec = AgentRecorder(tmp_path / "strict.sqlite", strict=True)
    rec.start()
    conversation = rec.conversation("chat")
    try:
        with pytest.raises(IntegrationError, match="turn_required"):
            with conversation.model_call({"messages": []}) as call:
                call.done(dict(NATIVE))
    finally:
        rec.close()


@pytest.mark.parametrize("disabled", [False, True], ids=["correct-use", "explicitly-disabled"])
def test_correct_or_disabled_use_emits_no_library_warning(tmp_path, caplog, disabled):
    """AR-EZ-04 (valid neighbors): correct use and deliberate disabling stay quiet."""
    caplog.set_level(logging.DEBUG, logger="evidattice")
    rec = AgentRecorder(None if disabled else tmp_path / "correct.sqlite")
    rec.start()
    received = host_flow(rec, repeats=2, use_turn=True)
    rec.close()

    check.equal(received, [NATIVE] * 2, msg="Native results are unchanged.")
    check.equal(rec.diagnostics, (), msg="Correct or deliberately disabled use records no integration note.")
    check.equal([record.getMessage() for record in library_warnings(caplog.records)], [],
                msg="Correct or deliberately disabled use must not log any library warning.")


def test_strict_never_started_names_the_missing_start(tmp_path):
    """AR-EZ-05: strict mode reports the real cause, not a turn the host did open."""
    rec = AgentRecorder(tmp_path / "strict-never-started.sqlite", strict=True)  # start() omitted
    with pytest.raises(IntegrationError) as raised:
        conversation = rec.conversation("chat")
        with conversation.turn(PROMPT):
            with conversation.model_call({"messages": []}) as call:
                call.done(dict(NATIVE))
    rendered = str(raised.value)
    check.is_in("conversation_unavailable", rendered,
                msg="A recorder that never started must be reported as the unavailable conversation.")
    check.is_not_in("turn_required", rendered,
                    msg="The host opened a turn; blaming the turn hides the missing start().")
