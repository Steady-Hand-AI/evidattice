from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Iterator, Mapping
from os import PathLike
from types import TracebackType
from typing import Any, Generic, Literal, Never, ParamSpec, Protocol, Required, Self, TypedDict, TypeVar, overload

from ._types import CaptureResult, CaptureScope, CloseResult, Health, _CaptureMode, _RetentionPolicy
from ._values import MISSING, _Missing

__all__ = ("AgentRecorder", "IntegrationError")

_Path = str | PathLike[str]
_MessageKey = TypeVar("_MessageKey", bound=str | None)
_ToolMessage = TypeVar("_ToolMessage", bound=Mapping[str, Any])
_Value = TypeVar("_Value")
_ModelResult = TypeVar("_ModelResult", covariant=True)
_Parameters = ParamSpec("_Parameters")
_ListParameters = ParamSpec("_ListParameters")
_CallParameters = ParamSpec("_CallParameters")
_ListResult = TypeVar("_ListResult", covariant=True)
_CallResult = TypeVar("_CallResult", covariant=True)
_Chunk = TypeVar("_Chunk", covariant=True)

class _Diagnostic(TypedDict):
    reason: str
    hint: str
    count: int

class _ToolCall(Protocol):
    @property
    def choice_index(self) -> int: ...
    @property
    def tool_index(self) -> int: ...
    @property
    def provider_ref(self) -> str | None: ...
    @property
    def id(self) -> str | None: ...
    @property
    def receipt(self) -> CaptureResult: ...
    @property
    def name(self) -> str | None: ...
    @property
    def arguments_raw(self) -> str | None: ...
    @property
    def arguments(self) -> Any: ...

class _NativeMCP(Protocol[_ListParameters, _ListResult, _CallParameters, _CallResult]):
    def list_tools(
        self, *args: _ListParameters.args, **kwargs: _ListParameters.kwargs,
    ) -> Awaitable[_ListResult]: ...
    def call_tool(
        self, *args: _CallParameters.args, **kwargs: _CallParameters.kwargs,
    ) -> Awaitable[_CallResult]: ...

# Recognize literal payloads while leaving arbitrary native options in the mapping overload.
class _ChatPayload(TypedDict, total=False):
    model: Required[str]
    messages: Required[object]
    api_base: object
    api_key: object
    base_url: object
    client_args: object
    extra_body: object
    extra_headers: object
    extra_query: object
    frequency_penalty: object
    headers: object
    logit_bias: object
    logprobs: object
    max_completion_tokens: object
    max_tokens: object
    metadata: object
    min_p: object
    n: object
    num_batch: object
    num_ctx: object
    num_keep: object
    num_predict: object
    parallel_tool_calls: object
    presence_penalty: object
    prompt_cache_key: object
    provider: object
    reasoning_effort: object
    repeat_last_n: object
    repeat_penalty: object
    response_format: object
    seed: object
    service_tier: object
    session_label: object
    stop: object
    store: object
    stream_options: object
    temperature: object
    timeout: object
    tools: object
    tool_choice: object
    top_k: object
    top_logprobs: object
    top_p: object
    typical_p: object
    user: object

class _StreamingPayload(_ChatPayload):
    stream: Literal[True]

class _NonStreamingPayload(_ChatPayload, total=False):
    stream: Literal[False] | None

class _ChatStream(Protocol[_Chunk]):
    @property
    def response(self) -> Any: ...
    def __aiter__(self) -> AsyncIterator[_Chunk]: ...
    async def __anext__(self) -> _Chunk: ...
    async def close(self) -> None: ...
    async def aclose(self) -> None: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        traceback: TracebackType | None, /,
    ) -> None: ...

class _SyncChatStream(Protocol[_Chunk]):
    @property
    def response(self) -> Any: ...
    def __iter__(self) -> Iterator[_Chunk]: ...
    def __next__(self) -> _Chunk: ...
    def close(self) -> None: ...
    def __enter__(self) -> Self: ...
    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        traceback: TracebackType | None, /,
    ) -> None: ...

class _SyncStreamingCreate(Protocol[_Chunk]):
    def __call__(
        self, *, model: str, messages: Any, stream: Literal[True],
    ) -> Iterator[_Chunk]: ...

class _SyncChatCreate(Protocol[_ModelResult, _Chunk]):
    @overload
    def __call__(
        self, *, model: str, messages: Any, stream: Literal[False] = False,
    ) -> _ModelResult: ...
    @overload
    def __call__(
        self, *, model: str, messages: Any, stream: Literal[True],
    ) -> Iterator[_Chunk]: ...

class _StreamingCreate(Protocol[_Chunk]):
    def __call__(
        self, *, model: str, messages: Any, stream: Literal[True],
    ) -> Awaitable[AsyncIterator[_Chunk]]: ...

class _ChatCreate(Protocol[_ModelResult, _Chunk]):
    @overload
    def __call__(
        self, *, model: str, messages: Any, stream: Literal[False] = False,
    ) -> Awaitable[_ModelResult]: ...
    @overload
    def __call__(
        self, *, model: str, messages: Any, stream: Literal[True],
    ) -> Awaitable[AsyncIterator[_Chunk]]: ...

class IntegrationError(ValueError):
    reason: str
    hint: str
    def __init__(self, reason: str, hint: str) -> None: ...

class AgentRecorder:
    enabled: bool
    path: _Path | None
    strict: bool
    binding_limit: int
    prepared_byte_limit: int
    key_byte_limit: int
    def __init__(
        self,
        path: _Path | None = "evidattice.sqlite",
        *,
        capture: _CaptureMode = "content",
        comparisons: bool = True,
        all_model_calls_recorded: bool = True,
        enabled: bool = True,
        strict: bool = False,
        binding_limit: int = 1024,
        prepared_byte_limit: int = 1048576,
        key_byte_limit: int = 256,
        limits: Mapping[str, int] | None = None,
        environment: object = None,
        retention_policy: _RetentionPolicy | None = None,
        mode: Literal["append", "exclusive", "overwrite"] = "append",
    ) -> None: ...
    @property
    def run_id(self) -> str | None: ...
    @property
    def diagnostics(self) -> tuple[_Diagnostic, ...]: ...
    def start(self, path: _Path | None | _Missing = MISSING) -> Self: ...
    def __enter__(self) -> Self: ...
    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]: ...
    def conversation(
        self,
        name: str,
        *,
        is_tool_message: Callable[[Any], bool] | None = None,
        key: Callable[[Any], str | None] | None = None,
    ) -> Conversation: ...
    def mcp(
        self,
        native: _NativeMCP[_ListParameters, _ListResult, _CallParameters, _CallResult],
        *,
        name: str = "tools",
        kind: Literal["client", "session", "session_legacy"] | None = None,
    ) -> _MCP[_ListParameters, _ListResult, _CallParameters, _CallResult]: ...
    def close(self, timeout: float = 5.0) -> CloseResult | None: ...
    async def aclose(self, timeout: float = 5.0) -> CloseResult | None: ...
    def health(self) -> Health | None: ...
    def finalize(self, timeout: float = 5.0) -> CloseResult | None: ...

class Conversation:
    name: str
    @property
    def binding_count(self) -> int: ...
    @property
    def prepared_bytes(self) -> int: ...
    def close(self) -> None: ...
    def __enter__(self) -> Self: ...
    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        traceback: TracebackType | None, /,
    ) -> Literal[False]: ...
    def turn(
        self,
        prompt: object,
        *,
        conditions: object = None,
        dataset_item_id: str | None = None,
        repeat_index: int | None = None,
    ) -> _Turn: ...
    @overload
    def model_call(
        self,
        payload: Mapping[str, object],
        *,
        message_keys: list[_MessageKey] | tuple[str | None, ...] | None = None,
        create: None = None,
        name: str = "model",
        record_usage: bool = False,
    ) -> _Model[Never]: ...
    @overload
    def model_call(
        self,
        payload: _StreamingPayload,
        *,
        message_keys: list[_MessageKey] | tuple[str | None, ...] | None = None,
        create: _StreamingCreate[_Chunk],
        name: str = "model",
        record_usage: bool = False,
    ) -> _Model[Awaitable[_ChatStream[_Chunk]]]: ...
    @overload
    def model_call(
        self,
        payload: _NonStreamingPayload,
        *,
        message_keys: list[_MessageKey] | tuple[str | None, ...] | None = None,
        create: _ChatCreate[_ModelResult, _Chunk],
        name: str = "model",
        record_usage: bool = False,
    ) -> _Model[Awaitable[_ModelResult]]: ...
    @overload
    def model_call(
        self,
        payload: Mapping[str, object],
        *,
        message_keys: list[_MessageKey] | tuple[str | None, ...] | None = None,
        create: _ChatCreate[_ModelResult, _Chunk],
        name: str = "model",
        record_usage: bool = False,
    ) -> _Model[Awaitable[_ModelResult | _ChatStream[_Chunk]]]: ...
    @overload
    def model_call(
        self,
        payload: _StreamingPayload,
        *,
        message_keys: list[_MessageKey] | tuple[str | None, ...] | None = None,
        create: _SyncStreamingCreate[_Chunk],
        name: str = "model",
        record_usage: bool = False,
    ) -> _Model[_SyncChatStream[_Chunk]]: ...
    @overload
    def model_call(
        self,
        payload: _NonStreamingPayload,
        *,
        message_keys: list[_MessageKey] | tuple[str | None, ...] | None = None,
        create: _SyncChatCreate[_ModelResult, _Chunk],
        name: str = "model",
        record_usage: bool = False,
    ) -> _Model[_ModelResult]: ...
    @overload
    def model_call(
        self,
        payload: Mapping[str, object],
        *,
        message_keys: list[_MessageKey] | tuple[str | None, ...] | None = None,
        create: _SyncChatCreate[_ModelResult, _Chunk],
        name: str = "model",
        record_usage: bool = False,
    ) -> _Model[_ModelResult | _SyncChatStream[_Chunk]]: ...
    @overload
    def model_call(
        self,
        payload: Mapping[str, object],
        *,
        message_keys: list[_MessageKey] | tuple[str | None, ...] | None = None,
        create: Callable[..., _ModelResult] | None,
        name: str = "model",
        record_usage: bool = False,
    ) -> _Model[_ModelResult]: ...
    def host_call(self, name: str, arguments: object) -> _Choice: ...

class _Turn:
    scope: CaptureScope | None
    def __enter__(self) -> Self: ...
    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        traceback: TracebackType | None, /,
    ) -> Literal[False]: ...

class _Model(Generic[_ModelResult]):
    scope: CaptureScope | None
    request: CaptureResult | None
    @property
    def tool_calls(self) -> tuple[_ToolCall, ...]: ...
    def __enter__(self) -> Self: ...
    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> Literal[False]: ...
    def done(self, response: _Value, *, tool_calls: list[Any] | tuple[Any, ...] | None = None) -> _Value: ...
    def create(self) -> _ModelResult: ...
    @overload
    def choice(
        self,
        name: object,
        arguments: _Missing = MISSING,
        *,
        raw: object = None,
        choice_index: int | None = None,
        tool_index: int | None = None,
        tool_call_id: str | None = None,
    ) -> _Choice: ...
    @overload
    def choice(
        self,
        name: str,
        arguments: object,
        *,
        raw: object = None,
        choice_index: int | None = None,
        tool_index: int | None = None,
        tool_call_id: str | None = None,
    ) -> _Choice: ...

class _Choice:
    name: str | None
    arguments: Any
    receipt: CaptureResult | None
    scope: CaptureScope | None
    def run(self, *, local: bool = False) -> _Attempt: ...
    @overload
    def refuse(self, message: _Missing = MISSING) -> CaptureResult | None: ...
    @overload
    def refuse(
        self,
        message: str,
        *,
        tool_call_id: str | None = None,
        prepared: bool = False,
        key: str | None | _Missing = MISSING,
    ) -> dict[str, Any]: ...
    @overload
    def refuse(
        self,
        message: _ToolMessage,
        *,
        tool_call_id: str | None = None,
        prepared: bool = False,
        key: str | None | _Missing = MISSING,
    ) -> _ToolMessage: ...
    @overload
    def defer(self, message: _Missing = MISSING) -> CaptureResult | None: ...
    @overload
    def defer(
        self,
        message: str,
        *,
        tool_call_id: str | None = None,
        prepared: bool = False,
        key: str | None | _Missing = MISSING,
    ) -> dict[str, Any]: ...
    @overload
    def defer(
        self,
        message: _ToolMessage,
        *,
        tool_call_id: str | None = None,
        prepared: bool = False,
        key: str | None | _Missing = MISSING,
    ) -> _ToolMessage: ...
    def answer(
        self, message: _Value, *, prepared: bool = False, key: str | None | _Missing = MISSING,
    ) -> _Value: ...
    def answer_mcp(
        self,
        result: object,
        *,
        tool_call_id: str | None = None,
        transform: Callable[[list[str]], str] | None = None,
        key: str | None | _Missing = MISSING,
    ) -> dict[str, Any]: ...

class _Attempt:
    scope: CaptureScope | None
    def __enter__(self) -> Self: ...
    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        traceback: TracebackType | None, /,
    ) -> Literal[False]: ...
    def call(
        self, function: Callable[_Parameters, _Value], *args: _Parameters.args, **kwargs: _Parameters.kwargs,
    ) -> _Value: ...
    async def acall(
        self, function: Callable[_Parameters, Awaitable[_Value]], *args: _Parameters.args,
        **kwargs: _Parameters.kwargs,
    ) -> _Value: ...
    def answer(
        self, message: _Value, *, prepared: bool = False, key: str | None | _Missing = MISSING,
    ) -> _Value: ...
    def answer_mcp(
        self,
        result: object,
        *,
        tool_call_id: str | None = None,
        transform: Callable[[list[str]], str] | None = None,
        key: str | None | _Missing = MISSING,
    ) -> dict[str, Any]: ...

class _MCP(Generic[_ListParameters, _ListResult, _CallParameters, _CallResult]):
    kind: Literal["client", "session", "session_legacy"]
    def list_tools(
        self, *args: _ListParameters.args, **kwargs: _ListParameters.kwargs,
    ) -> Coroutine[Any, Any, _ListResult]: ...
    def call_tool(
        self, *args: _CallParameters.args, **kwargs: _CallParameters.kwargs,
    ) -> Coroutine[Any, Any, _CallResult]: ...
