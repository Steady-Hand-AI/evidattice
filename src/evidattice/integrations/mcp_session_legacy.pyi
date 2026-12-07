from collections.abc import Coroutine
from datetime import timedelta
from typing import Any, Generic

from mcp.types import PaginatedRequestParams

from .. import Recorder
from .._types import CaptureResult, _RetentionPolicy
from ._mcp_capture import OperationEvidence as OperationEvidence
from ._typing import _ListResult, _MCPMetadata, _NativeMCP, _ProgressCallback, _ToolResult


class _LegacySessionObserver(Generic[_ListResult, _ToolResult]):
    def list_tools(self, cursor: str | None = None, *, params: PaginatedRequestParams | None = None,
                   evidence: OperationEvidence | None = None) -> Coroutine[Any, Any, _ListResult]: ...

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None,
                  read_timeout_seconds: timedelta | None = None,
                  progress_callback: _ProgressCallback | None = None, *, meta: _MCPMetadata | None = None,
                  evidence: OperationEvidence | None = None,
                  decision: CaptureResult | None = None) -> Coroutine[Any, Any, _ToolResult]: ...


def wrap_session(recorder: Recorder, native_session: _NativeMCP[_ListResult, _ToolResult], *,
                 client_id: str, server_key: str | None = None,
                 retention_policy: _RetentionPolicy | None = None) -> _LegacySessionObserver[_ListResult, _ToolResult]: ...
