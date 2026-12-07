"""Shared types for optional adapters, independent of their SDK imports."""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol, TypeAlias, TypeVar


_ModelAnnotations: TypeAlias = list[dict[str, Any]]
_ModelInsertions: TypeAlias = list[dict[str, Any]] | tuple[dict[str, Any], ...]
_MCPMetadata: TypeAlias = Mapping[str, Any]
_ProgressCallback: TypeAlias = Callable[[float, float | None, str | None], Awaitable[None]]

_ListResult = TypeVar("_ListResult")
_ToolResult = TypeVar("_ToolResult")
_ListResultCo = TypeVar("_ListResultCo", covariant=True)
_ToolResultCo = TypeVar("_ToolResultCo", covariant=True)


class _NativeMCP(Protocol[_ListResultCo, _ToolResultCo]):
    """The adapter uses only the supplied list and call methods."""

    @property
    def list_tools(self) -> Callable[..., Awaitable[_ListResultCo]]: ...

    @property
    def call_tool(self) -> Callable[..., Awaitable[_ToolResultCo]]: ...
