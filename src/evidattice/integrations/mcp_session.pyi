from collections.abc import Coroutine, Mapping
from typing import Any, Generic, Literal, overload

from mcp_types import InputRequiredResult, PaginatedRequestParams, Result

from .. import Recorder
from .._types import CaptureResult, _RetentionPolicy
from ._mcp_capture import OperationEvidence as OperationEvidence
from ._typing import _ListResult, _MCPMetadata, _NativeMCP, _ProgressCallback, _ToolResult


class _SessionObserver(Generic[_ListResult, _ToolResult]):
    def list_tools(self, *, params: PaginatedRequestParams | None = None,
                   evidence: OperationEvidence | None = None) -> Coroutine[Any, Any, _ListResult]: ...

    @overload
    def call_tool(self, name: str, arguments: dict[str, Any] | None = None,
                  read_timeout_seconds: float | None = None,
                  progress_callback: _ProgressCallback | None = None, *,
                  input_responses: Mapping[str, Any] | None = None, request_state: str | None = None,
                  meta: _MCPMetadata | None = None, allow_input_required: Literal[False] = False,
                  allow_claimed: Literal[False] = False, evidence: OperationEvidence | None = None,
                  decision: CaptureResult | None = None) -> Coroutine[Any, Any, _ToolResult]: ...

    @overload
    def call_tool(self, name: str, arguments: dict[str, Any] | None = None,
                  read_timeout_seconds: float | None = None,
                  progress_callback: _ProgressCallback | None = None, *,
                  input_responses: Mapping[str, Any] | None = None, request_state: str | None = None,
                  meta: _MCPMetadata | None = None, allow_input_required: bool = False,
                  allow_claimed: bool = False, evidence: OperationEvidence | None = None,
                  decision: CaptureResult | None = None) -> Coroutine[Any, Any, _ToolResult | InputRequiredResult | Result]: ...


def wrap_session(recorder: Recorder, native_session: _NativeMCP[_ListResult, _ToolResult], *,
                 client_id: str, server_key: str | None = None,
                 retention_policy: _RetentionPolicy | None = None) -> _SessionObserver[_ListResult, _ToolResult]: ...
