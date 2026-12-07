from collections.abc import Coroutine, Mapping
from typing import Any, Generic, Literal

from .. import Recorder
from .._types import CaptureResult, _RetentionPolicy
from ._mcp_capture import OperationEvidence as OperationEvidence
from ._typing import _ListResult, _MCPMetadata, _NativeMCP, _ProgressCallback, _ToolResult


class _MCPObserver(Generic[_ListResult, _ToolResult]):
    def list_tools(self, *, evidence: OperationEvidence | None = None, cursor: str | None = None,
                   meta: _MCPMetadata | None = None,
                   cache_mode: Literal["use", "refresh", "bypass"] = "use") -> Coroutine[Any, Any, _ListResult]: ...

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None,
                  read_timeout_seconds: float | None = None,
                  progress_callback: _ProgressCallback | None = None, *,
                  evidence: OperationEvidence | None = None, decision: CaptureResult | None = None,
                  input_responses: Mapping[str, Any] | None = None, request_state: str | None = None,
                  meta: _MCPMetadata | None = None) -> Coroutine[Any, Any, _ToolResult]: ...


def wrap_mcp(recorder: Recorder, native_client: _NativeMCP[_ListResult, _ToolResult], *,
             client_id: str, server_key: str | None = None,
             retention_policy: _RetentionPolicy | None = None) -> _MCPObserver[_ListResult, _ToolResult]: ...
