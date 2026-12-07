"""Optional observation of the supported asynchronous Chat Completions method.

The host retains its native client, retry policy, results, and stream lifecycle.
Only submitted ordinary JSON and actually consumed responses are observed.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from functools import wraps
import inspect
from typing import Any, Literal, Protocol, Required, TYPE_CHECKING, TypedDict, TypeVar, Unpack, overload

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
    from collections.abc import Iterable, Mapping

    from openai import NotGiven, Omit, Timeout
    from openai._types import SequenceNotStr
    from openai.types.chat import (
        ChatCompletion, ChatCompletionAudioParam, ChatCompletionChunk, ChatCompletionMessageParam,
        ChatCompletionPredictionContentParam, ChatCompletionStreamOptionsParam,
        ChatCompletionToolChoiceOptionParam, ChatCompletionToolUnionParam, completion_create_params,
    )
    from openai.types.shared import ChatModel, ReasoningEffort
    from openai.types.shared_params import Metadata

    class _ChatCreateOptions(TypedDict, total=False):
        # The SDK body TypedDict describes serialized values. The method also accepts Omit.
        messages: Required[Iterable[ChatCompletionMessageParam]]
        model: Required[str | ChatModel]
        audio: ChatCompletionAudioParam | Omit | None
        frequency_penalty: float | Omit | None
        function_call: completion_create_params.FunctionCall | Omit
        functions: Iterable[completion_create_params.Function] | Omit
        logit_bias: dict[str, int] | Omit | None
        logprobs: bool | Omit | None
        max_completion_tokens: int | Omit | None
        max_tokens: int | Omit | None
        metadata: Metadata | Omit | None
        modalities: list[Literal["text", "audio"]] | Omit | None
        moderation: completion_create_params.Moderation | Omit | None
        n: int | Omit | None
        parallel_tool_calls: bool | Omit
        prediction: ChatCompletionPredictionContentParam | Omit | None
        presence_penalty: float | Omit | None
        prompt_cache_key: str | Omit | None
        prompt_cache_options: completion_create_params.PromptCacheOptions | Omit
        prompt_cache_retention: Literal["in_memory", "24h"] | Omit | None
        reasoning_effort: ReasoningEffort | Omit | None
        response_format: completion_create_params.ResponseFormat | Omit
        safety_identifier: str | Omit | None
        seed: int | Omit | None
        service_tier: Literal["auto", "default", "flex", "scale", "priority", "fast"] | Omit | None
        stop: str | SequenceNotStr[str] | Omit | None
        store: bool | Omit | None
        stream_options: ChatCompletionStreamOptionsParam | Omit | None
        temperature: float | Omit | None
        tool_choice: ChatCompletionToolChoiceOptionParam | Omit
        tools: Iterable[ChatCompletionToolUnionParam] | Omit
        top_logprobs: int | Omit | None
        top_p: float | Omit | None
        user: str | Omit
        verbosity: Literal["low", "medium", "high"] | Omit | None
        web_search_options: completion_create_params.WebSearchOptions | Omit
        extra_headers: Mapping[str, str | Omit] | None
        extra_query: Mapping[str, object] | None
        extra_body: object | None
        timeout: float | Timeout | NotGiven | None


__all__ = ["ModelEvidence", "ModelDecision", "wrap_model"]


_NativeResult = TypeVar("_NativeResult")
_NativeResultCo = TypeVar("_NativeResultCo", covariant=True)


class _NativeChatCreate(Protocol):
    @overload
    async def __call__(self, *, stream: Literal[False] = False,
                       **sdk_kwargs: Unpack[_ChatCreateOptions]) -> ChatCompletion: ...

    @overload
    async def __call__(self, *, stream: Literal[True],
                       **sdk_kwargs: Unpack[_ChatCreateOptions]) -> AsyncStream[ChatCompletionChunk]: ...


class _RecordedChatCreate(Protocol):
    @overload
    def __call__(
        self, *, stream: Literal[False] | Omit | None = None, evidence: ModelEvidence | None = None,
        annotations: _ModelAnnotations | None = None, insertions: _ModelInsertions = (),
        **sdk_kwargs: Unpack[_ChatCreateOptions],
    ) -> Coroutine[Any, Any, ChatCompletion]: ...

    @overload
    def __call__(
        self, *, stream: Literal[True], evidence: ModelEvidence | None = None,
        annotations: _ModelAnnotations | None = None, insertions: _ModelInsertions = (),
        **sdk_kwargs: Unpack[_ChatCreateOptions],
    ) -> Coroutine[Any, Any, ObservedStream[ChatCompletionChunk]]: ...

    @overload
    def __call__(
        self, *, stream: bool, evidence: ModelEvidence | None = None,
        annotations: _ModelAnnotations | None = None, insertions: _ModelInsertions = (),
        **sdk_kwargs: Unpack[_ChatCreateOptions],
    ) -> Coroutine[Any, Any, ChatCompletion | ObservedStream[ChatCompletionChunk]]: ...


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
