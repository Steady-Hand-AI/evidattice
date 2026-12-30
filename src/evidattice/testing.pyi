from typing import Literal

from .inspect import _Expected, _GateData, _MinimumActivity, _Path, _Success

__all__ = ["EvidenceReadError", "assert_evidence"]

class EvidenceReadError(Exception):
    reason: str
    def __init__(self, reason: str, message: str) -> None: ...

def assert_evidence(
    path: _Path = "evidattice.sqlite", *, run: str | None = None, expect: _Expected | None = None,
    min_activity: _MinimumActivity | None = None, allow_local_tools: bool = False,
) -> _Success[_GateData[Literal["pass"]]]: ...
