"""Optional observation of the supported asynchronous Chat Completions method.

The host retains its native client, retry policy, results, and stream lifecycle.
Only submitted ordinary JSON and actually consumed responses are observed.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from functools import wraps
import inspect
from typing import Any, Literal, Protocol, TYPE_CHECKING, TypeVar, overload

from .. import Recorder
from .._types import _RetentionPolicy

try:
    from openai import AsyncStream
except ImportError as error:
    raise ImportError("OpenAI observation requires evidattice[openai-chat]") from error

from ._common import capture_scope, claim_evidence, validate_label, validate_retention_policy
from ._model_capture import ModelCall, ModelDecision, ModelEvidence
from ._model_stream import ObservedStream
from ._typing import _ModelAnnotations, _ModelInsertions

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletion, ChatCompletionChunk, ChatCompletionMessageParam


__all__ = ["ModelEvidence", "ModelDecision", "wrap_model"]


_NativeResult = TypeVar("_NativeResult")
_NativeResultCo = TypeVar("_NativeResultCo", covariant=True)


class _NativeChatCreate(Protocol):
    @overload
    async def __call__(self, *, messages: Iterable[ChatCompletionMessageParam], model: str,
                       stream: Literal[False] = False) -> ChatCompletion: ...

    @overload
    async def __call__(self, *, messages: Iterable[ChatCompletionMessageParam], model: str,
                       stream: Literal[True]) -> AsyncStream[ChatCompletionChunk]: ...


class _RecordedChatCreate(Protocol):
    @overload
    def __call__(self, *, messages: Iterable[ChatCompletionMessageParam], model: str,
                 stream: Literal[False] | None = None, evidence: ModelEvidence | None = None,
                 annotations: _ModelAnnotations | None = None, insertions: _ModelInsertions = (),
                 **sdk_kwargs: Any) -> Coroutine[Any, Any, ChatCompletion]: ...

    @overload
    def __call__(self, *, messages: Iterable[ChatCompletionMessageParam], model: str,
                 stream: Literal[True], evidence: ModelEvidence | None = None,
                 annotations: _ModelAnnotations | None = None, insertions: _ModelInsertions = (),
                 **sdk_kwargs: Any) -> Coroutine[Any, Any, ObservedStream[ChatCompletionChunk]]: ...

    @overload
    def __call__(self, *, messages: Iterable[ChatCompletionMessageParam], model: str,
                 stream: bool, evidence: ModelEvidence | None = None,
                 annotations: _ModelAnnotations | None = None, insertions: _ModelInsertions = (),
                 **sdk_kwargs: Any) -> Coroutine[Any, Any, ChatCompletion | ObservedStream[ChatCompletionChunk]]: ...


class _RecordedCreate(Protocol[_NativeResultCo]):
    def __call__(self, *, evidence: ModelEvidence | None = None,
                 annotations: _ModelAnnotations | None = None, insertions: _ModelInsertions = (),
                 **sdk_kwargs: Any) -> Coroutine[Any, Any, _NativeResultCo]: ...


# The SDK overload models stream decoration. A host-supplied callable can have
# its own keyword and result types, which are forwarded by the generic arm.
@overload
def wrap_model(recorder: Recorder, native_create: _NativeChatCreate, *,  # type: ignore[overload-overlap]
               instance_id: str, retention_policy: _RetentionPolicy | None = None,
               record_usage: bool = False) -> _RecordedChatCreate: ...


@overload
def wrap_model(recorder: Recorder, native_create: Callable[..., Awaitable[_NativeResult]], *,
               instance_id: str, retention_policy: _RetentionPolicy | None = None,
               record_usage: bool = False) -> _RecordedCreate[_NativeResult]: ...


def wrap_model(recorder: Recorder, native_create: Callable[..., Awaitable[Any]], *,
               instance_id: str, retention_policy: _RetentionPolicy | None = None,
               record_usage: bool = False) -> _RecordedChatCreate | _RecordedCreate[Any]:
    """Wrap a host's asynchronous create method and return an awaitable callable.

    Supply fresh evidence and request annotations as needed. Native keyword
    arguments are forwarded, and streaming calls return an observed stream.

    ``record_usage=False`` omits normalized ``details_json.usage`` on terminal
    ``model.response`` events. Ordinary body capture and retention can still
    preserve native usage fields; this option does not redact response bodies.
    ``record_usage=True`` explicitly preserves reported prompt, cache-read and
    cache-write counts in those normalized details independently of body
    retention. Unknown counts are null. The host must request streaming usage
    and consume its aggregate::

        create = wrap_model(recorder, client.chat.completions.create,
                            instance_id="agent-model", record_usage=True)
        stream = await create(model=model_name, messages=messages, stream=True,
                              stream_options={"include_usage": True}, evidence=evidence)

    An aggregate has empty choices, so unconditional ``chunk.choices[0]`` is
    unsafe. Stopping at the content finish marker can leave counts null. The
    host still owns turn, stream and recorder cleanup; this wrapper injects no
    provider option and never drains, prefetches or issues an extra request.
    """
    if type(record_usage) is not bool:
        raise ValueError("record_usage must be a boolean")
    validate_label(instance_id, "instance_id")
    validate_retention_policy(retention_policy)
    signature = inspect.signature(native_create)

    @wraps(native_create)
    def create(*, evidence: ModelEvidence | None = None, annotations: _ModelAnnotations | None = None,
               insertions: _ModelInsertions = (), **sdk_kwargs: Any) -> Coroutine[Any, Any, Any]:
        signature.bind(**sdk_kwargs)
        evidence = claim_evidence(evidence, ModelEvidence)
        scope = capture_scope(evidence, recorder)

        async def execute():
            call = ModelCall(recorder, scope, instance_id, evidence,
                             retention_policy=retention_policy, record_usage=record_usage)
            call.request(sdk_kwargs, annotations, insertions)
            try:
                native = await native_create(**sdk_kwargs)
            except asyncio.CancelledError:
                call.terminal(state="cancelled")
                raise
            except BaseException:
                call.terminal(state="error")
                raise
            if isinstance(native, AsyncStream):
                return ObservedStream(native, call)
            call.normal(native)
            return native

        return execute()

    create.__doc__ = (
        "Return lazy Chat Completions work with the supplied SDK keywords. "
        "Optionally pass evidence, annotations and insertions for capture."
    )
    return create
