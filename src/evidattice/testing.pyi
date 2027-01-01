from typing import Literal, TypeAlias

from ._recorder import Recorder
from .behavior import BehaviorRecorder
from .easy import AgentRecorder
from .inspect import _Expected, _GateData, _MinimumActivity, _Path, _Success

__all__ = ["EvidenceReadError", "assert_evidence"]

_Target: TypeAlias = _Path | Recorder | AgentRecorder | BehaviorRecorder

class EvidenceReadError(Exception):
    reason: str
    def __init__(self, reason: str, message: str) -> None: ...

def assert_evidence(
    path: _Target = "evidattice.sqlite", *, run: str | None = None, run_id: str | None = None,
    expect: _Expected | None = None, min_activity: _MinimumActivity | None = None,
    allow_local_tools: bool = False,
) -> _Success[_GateData[Literal["pass"]]]: ...
