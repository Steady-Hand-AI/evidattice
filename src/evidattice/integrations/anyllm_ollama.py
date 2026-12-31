"""Observe submitted Ollama-provider AnyLLM calls and consumed normalized output.

This boundary does not observe wire identities or emulate the SDK's request
conversion. The host owns transport, iteration, retries and provider cleanup.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Coroutine
from functools import wraps
import inspect
from typing import Any, Generic, Literal, Protocol, Self, TYPE_CHECKING, TypeVar, overload

from .. import Recorder
from .._types import _RetentionPolicy

try:
    # Require the named optional SDK at this integration boundary only.
    import any_llm as _any_llm
    from ._model_capture import (
        ANYLLM_NON_BODY as _NON_BODY,
        ModelCall,
        ModelDecision,
        ModelEvidence,
        submitted_anyllm_body as _submitted_sync_body,
    )
except ImportError as error:
    raise ImportError("AnyLLM/Ollama observation requires evidattice[anyllm-ollama]") from error

from ._common import capture_scope, claim_evidence, copy_json, validate_label, validate_retention_policy
from ._model_stream import StreamCapture, cleanup_stream, read_chunk
from ._typing import _ModelAnnotations, _ModelInsertions

if TYPE_CHECKING:
    from any_llm.types.completion import ChatCompletionMessage


__all__ = ["ModelEvidence", "ModelDecision", "wrap_model"]

_OLLAMA_OPTIONS = frozenset((
    "num_keep", "seed", "num_predict", "top_k", "top_p", "min_p", "typical_p",
    "repeat_last_n", "temperature", "repeat_penalty", "presence_penalty",
    "frequency_penalty", "stop", "num_ctx", "num_batch",
))
_TOOL_TERMINAL_REASONS = frozenset(("stop", "tool_calls"))

_Chunk = TypeVar("_Chunk")
_ChunkCo = TypeVar("_ChunkCo", covariant=True)
_NativeResult = TypeVar("_NativeResult")
_NativeResultCo = TypeVar("_NativeResultCo", covariant=True)


class _CloseableIterator(Protocol[_ChunkCo]):
    def __anext__(self) -> Awaitable[_ChunkCo]: ...

    def aclose(self) -> Awaitable[None]: ...


def _supplied_body(bound):
    """Freeze supplied named arguments and only the specified hidden options."""
    body = {}
    for name, value in bound.arguments.items():
        parameter = bound.signature.parameters[name]
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            for key, item in value.items():
                if key in _NON_BODY:
                    continue
                if key not in _OLLAMA_OPTIONS:
                    raise ValueError("Unknown Ollama provider options cannot be captured")
                body[key] = item
        elif name not in _NON_BODY:
            body[name] = value
    body = copy_json(body)
    if type(body.get("messages")) is not list:
        raise ValueError("messages must expose an ordered ordinary JSON array")
    return body


class _ObservedIterator(Generic[_ChunkCo]):
    """The native AnyLLM iterator protocol, without OpenAI-only conveniences."""
    def __init__(self, native: _CloseableIterator[_ChunkCo], call: ModelCall) -> None:
        self._native = native
        self._capture = StreamCapture(
            call, representation="anyllm_ollama_stream/1",
            tool_terminal_reasons=_TOOL_TERMINAL_REASONS,
        )

    def __aiter__(self) -> Self:
        """Return the stream for caller-driven async iteration."""
        return self

    async def __anext__(self) -> _ChunkCo:
        """Read and return the next native chunk."""
        return await read_chunk(self._native, self._capture)

    async def aclose(self) -> None:
        """Close the native iterator and record the terminal observation."""
        return await cleanup_stream(self._capture, self._native.aclose)


def _is_closeable_iterator(native):
    """Decline unsupported returns without invoking or consuming them."""
    try:
        return isinstance(native, AsyncIterator) and callable(getattr(native, "aclose", None))
    except Exception:
        return False


class _NativeOllamaCreate(Protocol[_NativeResultCo, _ChunkCo]):
    @overload
    async def __call__(self, model: str, messages: list[dict[str, Any] | ChatCompletionMessage], *,
                       stream: Literal[True]) -> AsyncIterator[_ChunkCo]: ...

    @overload
    async def __call__(self, model: str, messages: list[dict[str, Any] | ChatCompletionMessage], *,
                       stream: Literal[False] | None = None) -> _NativeResultCo: ...


class _RecordedOllamaCreate(Protocol[_NativeResultCo, _ChunkCo]):
    @overload
    def __call__(self, model: str, messages: list[dict[str, Any] | ChatCompletionMessage], *,
                 stream: Literal[True], evidence: ModelEvidence | None = None,
                 annotations: _ModelAnnotations | None = None, insertions: _ModelInsertions = (),
                 **native_kwargs: Any) -> Coroutine[Any, Any, _ObservedIterator[_ChunkCo]]: ...

    @overload
    def __call__(self, model: str, messages: list[dict[str, Any] | ChatCompletionMessage], *,
                 stream: Literal[False] | None = None, evidence: ModelEvidence | None = None,
                 annotations: _ModelAnnotations | None = None, insertions: _ModelInsertions = (),
                 **native_kwargs: Any) -> Coroutine[Any, Any, _NativeResultCo]: ...

    @overload
    def __call__(self, model: str, messages: list[dict[str, Any] | ChatCompletionMessage], *,
                 stream: bool, evidence: ModelEvidence | None = None,
                 annotations: _ModelAnnotations | None = None, insertions: _ModelInsertions = (),
                 **native_kwargs: Any) -> Coroutine[Any, Any, _NativeResultCo | _ObservedIterator[_ChunkCo]]: ...


def wrap_model(recorder: Recorder, native_acompletion: _NativeOllamaCreate[_NativeResult, _Chunk], *,
               instance_id: str, retention_policy: _RetentionPolicy | None = None
               ) -> _RecordedOllamaCreate[_NativeResult, _Chunk]:
    """Wrap a bound provider method, forwarding native values and closeable streams."""
    validate_label(instance_id, "instance_id")
    validate_retention_policy(retention_policy)
    signature = inspect.signature(native_acompletion)

    @wraps(native_acompletion)
    def create(*native_args: Any, evidence: ModelEvidence | None = None,
               annotations: _ModelAnnotations | None = None, insertions: _ModelInsertions = (),
               **native_kwargs: Any) -> Coroutine[Any, Any, Any]:
        bound = signature.bind(*native_args, **native_kwargs)
        evidence = claim_evidence(evidence, ModelEvidence)
        scope = capture_scope(evidence, recorder)

        async def execute():
            call = ModelCall(recorder, scope, instance_id, evidence,
                             retention_policy=retention_policy)
            call.request(bound, annotations, insertions, body_builder=_supplied_body)
            try:
                native = await native_acompletion(*native_args, **native_kwargs)
            except asyncio.CancelledError:
                call.terminal(state="cancelled")
                raise
            except BaseException:
                call.terminal(state="error")
                raise
            if _is_closeable_iterator(native):
                return _ObservedIterator(native, call)
            call.normal(native, tool_terminal_reasons=_TOOL_TERMINAL_REASONS)
            return native

        return execute()

    create.__doc__ = (
        "Return lazy provider work with the supplied native arguments. "
        "Optionally pass evidence, annotations and insertions for capture."
    )
    return create
