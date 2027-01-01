"""An SDK-independent capture core. Optional integrations live in their own modules."""
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import inspect as inspect
    from ._recorder import Recorder as Recorder
    from ._types import RecorderError as RecorderError
    from ._values import MISSING as MISSING
    from .behavior import BehaviorRecorder as BehaviorRecorder
    from .easy import AgentRecorder as AgentRecorder, IntegrationError as IntegrationError
    from .testing import EvidenceReadError as EvidenceReadError, assert_evidence as assert_evidence

__version__ = "0.6.0"
__all__ = [
    "Recorder",
    "RecorderError",
    "MISSING",
    "AgentRecorder",
    "IntegrationError",
    "BehaviorRecorder",
    "assert_evidence",
    "EvidenceReadError",
    "inspect",
]

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "Recorder": ("._recorder", "Recorder"),
    "RecorderError": ("._types", "RecorderError"),
    "MISSING": ("._values", "MISSING"),
    "AgentRecorder": (".easy", "AgentRecorder"),
    "IntegrationError": (".easy", "IntegrationError"),
    "BehaviorRecorder": (".behavior", "BehaviorRecorder"),
    "assert_evidence": (".testing", "assert_evidence"),
    "EvidenceReadError": (".testing", "EvidenceReadError"),
    "inspect": (".inspect", None),
}

if not TYPE_CHECKING:
    def __getattr__(name: str) -> Any:
        target = _LAZY_EXPORTS.get(name)
        if target is None:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        module_name, attr = target
        module = importlib.import_module(module_name, __name__)
        value = module if attr is None else getattr(module, attr)
        globals()[name] = value
        return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
