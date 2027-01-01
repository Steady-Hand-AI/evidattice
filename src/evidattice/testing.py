"""Evidence assertions for ordinary Python tests."""
import sys

from . import inspect
from ._inspect_text import render
from ._recorder import Recorder

__all__ = ["EvidenceReadError", "assert_evidence"]


class EvidenceReadError(Exception):
    """An unavailable verdict with a display message and the original reason code."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


def _is_recorder(target):
    if isinstance(target, Recorder):
        return True
    for module_name, attr_name in (("evidattice.easy", "AgentRecorder"),
                                   ("evidattice.behavior", "BehaviorRecorder")):
        module = sys.modules.get(module_name)
        cls = None if module is None else getattr(module, attr_name, None)
        if cls is not None and isinstance(target, cls):
            return True
    return False


def assert_evidence(path="evidattice.sqlite", *, run=None, run_id=None, expect=None,
                    min_activity=None, allow_local_tools=False):
    """Return the passing gate result for a recording path, directory, or recorder.

    Pass a file path, a directory (selecting the newest regular ``.sqlite``
    recording), or a ``Recorder`` / ``AgentRecorder`` / ``BehaviorRecorder``
    instance (binding strictly to ``(recorder.path, recorder.run_id)``). Passing a
    disabled or unstarted recorder raises ``EvidenceReadError("recording_disabled", ...)``.
    ``run_id`` is accepted as a keyword alias for ``run``; passing both with
    conflicting values, or conflicting with a bound recorder's ``run_id``,
    raises ``ValueError``.
    When expect and min_activity are omitted, inspect.gate infers the policy
    from the recording's producers. Supply explicit boundaries or minimum
    recorded activity to override the inferred profile.
    FAIL and UNKNOWN raise AssertionError with the bounded gate explanation.
    Unavailable evidence and invalid configuration raise EvidenceReadError.
    Set allow_local_tools=True to compare MCP answers only.
    """
    if type(allow_local_tools) is not bool:
        raise EvidenceReadError("invalid_allow_local_tools", "allow_local_tools must be a boolean.")
    if run is not None and run_id is not None and (type(run) is not type(run_id) or run != run_id):
        raise ValueError("Conflicting run and run_id arguments.")
    selected_run = run_id if run is None else run
    if _is_recorder(path):
        rec_path, rec_run_id = path.path, path.run_id
        if rec_path is None or rec_run_id is None:
            raise EvidenceReadError(
                "recording_disabled",
                "The recorder is disabled or has not started a recording run.",
            )
        if selected_run is not None and (type(selected_run) is not str or selected_run != rec_run_id):
            raise ValueError("Explicit run conflicts with the recorder's run_id.")
        path, selected_run = rec_path, rec_run_id
    result = inspect.gate(path, run_id=selected_run, expect=expect, min_activity=min_activity,
                          answers="mcp" if allow_local_tools else "all")
    if not result["ok"]:
        error = result["error"]
        raise EvidenceReadError(error["reason"], error["message"])
    if result["data"]["status"] == "pass":
        return result
    raise AssertionError(render(result))
