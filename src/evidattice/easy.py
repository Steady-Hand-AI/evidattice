"""Explicit host integration without application-owned capture bookkeeping.

Only ordinary JSON and the named native SDK adapters are supported. Importing
this module starts no writer and imports no optional SDK.
"""
import asyncio
from collections.abc import AsyncIterator, Iterator, Mapping, MutableMapping
from contextvars import ContextVar
import dataclasses
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
import enum
import functools
import inspect
import json
import logging
import math
import os
import sys
import uuid
import weakref

from . import MISSING, Recorder
from ._config import timeout_seconds
from ._logging import emit
from ._storage import resolve_recording_path
from .integrations._common import (EvidenceBase, copy_json, policy_retention,
                                   validate_label, validate_retention_policy)

__all__ = ("AgentRecorder", "IntegrationError")
_ACTIVE = ContextVar("evidattice_easy_attempt", default=None)
_TURN = ContextVar("evidattice_easy_turn", default=None)
_MCP_KINDS = ("client", "session", "session_legacy")
_logger = logging.getLogger(__name__)


def _method_params(native, name):
    try:
        method = getattr(native, name, None)
        return inspect.signature(method).parameters if callable(method) else None
    except (TypeError, ValueError):
        return None


def _detect_mcp_kind(native):
    list_params = _method_params(native, "list_tools")
    if list_params is not None:
        if "cache_mode" in list_params:
            return "client"
        if "params" in list_params:
            return "session_legacy" if "cursor" in list_params else "session"
        cursor = list_params.get("cursor")
        if cursor is not None and cursor.kind in (
            inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD
        ):
            return "session_legacy"
    call_params = _method_params(native, "call_tool")
    if call_params is not None and ("allow_input_required" in call_params or "allow_claimed" in call_params):
        return "session"
    return "client"


def _unwrap_callable(target):
    seen = set()
    while target is not None and id(target) not in seen:
        seen.add(id(target))
        yield target
        if isinstance(target, functools.partial):
            target = target.func
        elif hasattr(target, "__wrapped__"):
            target = target.__wrapped__
        elif not inspect.isfunction(target) and not inspect.ismethod(target) and callable(getattr(target, "__call__", None)):
            call = target.__call__
            if call is target:
                break
            target = call
        else:
            break


def _is_async_callable(native):
    return any(inspect.iscoroutinefunction(target) for target in _unwrap_callable(native))


def _is_anyllm_callable(native):
    for target in _unwrap_callable(native):
        module = getattr(target, "__module__", None)
        if isinstance(module, str) and (module == "any_llm" or module.startswith("any_llm.")):
            return True
        owner = getattr(target, "__self__", None)
        if owner is not None:
            owner_module = getattr(type(owner), "__module__", None)
            if isinstance(owner_module, str) and (owner_module == "any_llm" or owner_module.startswith("any_llm.")):
                return True
    return False


def _extract_tool_call(tool_call):
    if isinstance(tool_call, Mapping):
        tc_id = tool_call.get("id")
        if tc_id is None:
            tc_id = tool_call.get("provider_ref")
        fn = tool_call.get("function")
        if isinstance(fn, Mapping):
            fn_name, raw_args = fn.get("name"), fn.get("arguments")
        elif fn is not None:
            fn_name, raw_args = getattr(fn, "name", None), getattr(fn, "arguments", None)
        else:
            fn_name = tool_call.get("name")
            raw_args = tool_call.get("arguments", MISSING)
            if raw_args is MISSING:
                raw_args = tool_call.get("arguments_raw")
    else:
        tc_id = getattr(tool_call, "id", None)
        if tc_id is None:
            tc_id = getattr(tool_call, "provider_ref", None)
        fn = getattr(tool_call, "function", None)
        if isinstance(fn, Mapping):
            fn_name, raw_args = fn.get("name"), fn.get("arguments")
        elif fn is not None:
            fn_name, raw_args = getattr(fn, "name", None), getattr(fn, "arguments", None)
        else:
            fn_name = getattr(tool_call, "name", None)
            raw_args = getattr(tool_call, "arguments", MISSING)
            if raw_args is MISSING:
                raw_args = getattr(tool_call, "arguments_raw", None)
    if raw_args is None or raw_args is MISSING:
        return tc_id, fn_name, None, True
    if type(raw_args) is str:
        if not raw_args:
            return tc_id, fn_name, {"raw": ""}, True
        try:
            return tc_id, fn_name, json.loads(raw_args), False
        except (ValueError, TypeError):
            return tc_id, fn_name, {"raw": raw_args}, True
    return tc_id, fn_name, raw_args, False


def _usable_ref(value):
    if type(value) is not str or not value:
        return None
    try:
        return value if len(value.encode("utf-8")) <= 256 else None
    except UnicodeError:
        return None


def _json_equal(left, right):
    try:
        return (
            json.dumps(copy_json(left), sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            == json.dumps(copy_json(right), sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        )
    except (TypeError, ValueError, RecursionError):
        return type(left) is type(right) and left == right


def _extract_raw_args_text(tool_call, fn_args, args_need_backfill):
    if isinstance(tool_call, Mapping):
        fn = tool_call.get("function")
        if isinstance(fn, Mapping):
            raw_args = fn.get("arguments")
        elif fn is not None:
            raw_args = getattr(fn, "arguments", None)
        else:
            raw_args = tool_call.get("arguments_raw", MISSING)
            if raw_args is MISSING:
                raw_args = tool_call.get("arguments", MISSING)
    else:
        fn = getattr(tool_call, "function", None)
        if isinstance(fn, Mapping):
            raw_args = fn.get("arguments")
        elif fn is not None:
            raw_args = getattr(fn, "arguments", None)
        else:
            raw_args = getattr(tool_call, "arguments_raw", MISSING)
            if raw_args is MISSING:
                raw_args = getattr(tool_call, "arguments", MISSING)
    if type(raw_args) is str:
        return raw_args
    if not args_need_backfill and fn_args is not None:
        try:
            return json.dumps(copy_json(fn_args), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            return None
    return None


def _extract_manual_tool_calls(response, tool_calls):
    candidates = []
    if tool_calls is not None:
        if type(tool_calls) not in (list, tuple):
            raise ValueError("tool_calls must be a list, tuple, or None")
        candidates = [(0, idx, item) for idx, item in enumerate(tool_calls)]
    elif response is not None and not isinstance(response, (str, bytes)):
        choices = response.get("choices") if isinstance(response, Mapping) else getattr(response, "choices", None)
        if type(choices) in (list, tuple):
            for pos, item in enumerate(choices):
                if item is None or isinstance(item, (str, bytes)):
                    continue
                raw_idx = item.get("index") if isinstance(item, Mapping) else getattr(item, "index", None)
                c_idx = raw_idx if type(raw_idx) is int and raw_idx >= 0 else pos
                msg = item.get("message") if isinstance(item, Mapping) else getattr(item, "message", None)
                if msg is None or isinstance(msg, (str, bytes)):
                    continue
                msg_tcs = msg.get("tool_calls") if isinstance(msg, Mapping) else getattr(msg, "tool_calls", None)
                if type(msg_tcs) in (list, tuple) and msg_tcs:
                    for t_idx, tc in enumerate(msg_tcs):
                        candidates.append((c_idx, t_idx, tc))
        if not candidates:
            top_tcs = response.get("tool_calls") if isinstance(response, Mapping) else getattr(response, "tool_calls", None)
            if type(top_tcs) in (list, tuple) and top_tcs:
                candidates = [(0, idx, item) for idx, item in enumerate(top_tcs)]
        if not candidates:
            msg = response.get("message") if isinstance(response, Mapping) else getattr(response, "message", None)
            if msg is not None and not isinstance(msg, (str, bytes)):
                msg_tcs = msg.get("tool_calls") if isinstance(msg, Mapping) else getattr(msg, "tool_calls", None)
                if type(msg_tcs) in (list, tuple) and msg_tcs:
                    candidates = [(0, idx, item) for idx, item in enumerate(msg_tcs)]
    if not candidates:
        return []
    extracted = []
    for c_idx, t_idx, item in candidates:
        if item is None or isinstance(item, (str, bytes)):
            continue
        tc_type = item.get("type") if isinstance(item, Mapping) else getattr(item, "type", None)
        if tc_type is not None and tc_type != "function":
            continue
        tc_id, fn_name, fn_args, args_need_backfill = _extract_tool_call(item)
        if type(fn_name) is not str or not fn_name:
            continue
        provider_ref = _usable_ref(tc_id)
        args_raw = _extract_raw_args_text(item, fn_args, args_need_backfill)
        if args_need_backfill and type(args_raw) is str:
            decision_args = None
        else:
            fn_args = _normalize_local_payload(fn_args)
            if fn_args is MISSING:
                decision_args = None
                args_raw = None
            else:
                decision_args = fn_args
                if args_raw is None:
                    args_raw = _extract_raw_args_text(item, fn_args, args_need_backfill)
        extracted.append((c_idx, t_idx, provider_ref, fn_name, fn_args, decision_args, args_raw))
    return extracted


def _canonical_decimal(value):
    if not value.is_finite():
        raise ValueError("decimal value must be finite")
    if value.is_zero():
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _takes_zero_required_args(fn):
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in signature.parameters.values():
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ) and param.default is inspect.Parameter.empty:
            return False
    return True


def _normalize_local_payload(value):
    """Normalize standard Python values to JSON, degrading opaque values to MISSING."""
    if value is MISSING:
        return MISSING
    try:
        return copy_json(value)
    except (TypeError, ValueError, RecursionError):
        pass
    seen = set()

    def convert(item):
        if isinstance(item, enum.Enum):
            obj_id = id(item)
            if obj_id in seen:
                raise ValueError("cyclic value")
            seen.add(obj_id)
            try:
                return convert(item.value)
            finally:
                seen.remove(obj_id)
        kind = type(item)
        if item is None or kind in (bool, int):
            return item
        if kind is float:
            if not math.isfinite(item):
                raise ValueError("non-finite float")
            return item
        if kind is str:
            item.encode("utf-8")
            return item
        if isinstance(item, Decimal):
            return _canonical_decimal(item)
        if isinstance(item, uuid.UUID):
            return str(item)
        if isinstance(item, (datetime, date, time)):
            return item.isoformat()
        if isinstance(item, os.PathLike):
            fspath = os.fspath(item)
            if type(fspath) is not str:
                raise ValueError("non-str path")
            fspath.encode("utf-8")
            return fspath
        obj_id = id(item)
        if obj_id in seen:
            raise ValueError("cyclic value")
        seen.add(obj_id)
        try:
            if (isinstance(item, tuple)
                    and type(getattr(item, "_fields", None)) is tuple
                    and callable(getattr(item, "_asdict", None))):
                return convert(item._asdict())
            if not isinstance(item, (type, Mapping)):
                if dataclasses.is_dataclass(item):
                    return {f.name: convert(getattr(item, f.name)) for f in dataclasses.fields(item)}
                model_dump = getattr(item, "model_dump", None)
                if callable(model_dump):
                    try:
                        dumped = model_dump(mode="json")
                    except TypeError:
                        dumped = model_dump()
                    return convert(dumped)
                to_dict = getattr(item, "to_dict", None)
                if callable(to_dict):
                    try:
                        dumped = to_dict(mode="json", warnings=False)
                    except TypeError:
                        try:
                            dumped = to_dict(mode="json")
                        except TypeError:
                            dumped = to_dict()
                    return convert(dumped)
                dict_method = getattr(item, "dict", None)
                if callable(dict_method) and _takes_zero_required_args(dict_method):
                    return convert(dict_method())
            if isinstance(item, Mapping):
                out = {}
                for k, v in item.items():
                    if type(k) is not str:
                        raise ValueError("mapping keys must be ordinary strings")
                    k.encode("utf-8")
                    out[k] = convert(v)
                return out
            if isinstance(item, (list, tuple)):
                return [convert(v) for v in item]
            if isinstance(item, (set, frozenset)):
                converted = [convert(v) for v in item]
                return sorted(
                    converted,
                    key=lambda elem: json.dumps(
                        elem, sort_keys=True, ensure_ascii=True,
                        separators=(",", ":"), allow_nan=False,
                    ),
                )
            raise ValueError("unsupported local payload")
        finally:
            seen.remove(obj_id)

    try:
        return copy_json(convert(value))
    except Exception:
        return MISSING


def _decision_arguments(decision):
    if decision.arguments is not None:
        return copy_json(decision.arguments)
    if type(decision.arguments_raw) is str:
        try:
            return copy_json(json.loads(decision.arguments_raw))
        except (ValueError, TypeError, RecursionError):
            return {"raw": decision.arguments_raw}
    return None


def _format_mcp_answer(result, *, tool_call_id=None, transform=None):
    """Format a complete nonempty text-only MCP result as an OpenAI tool message."""
    if tool_call_id is not None and (type(tool_call_id) is not str or not tool_call_id):
        raise ValueError("tool_call_id must be a nonempty string or None")
    error_message = "answer_mcp requires a complete nonempty text-only MCP result"
    if result is None:
        raise ValueError(error_message)
    if type(result) is dict:
        result_type = result.get("result_type", result.get("resultType", MISSING))
        content_blocks = result.get("content")
    else:
        result_type = getattr(result, "result_type", getattr(result, "resultType", MISSING))
        content_blocks = getattr(result, "content", None)
    if result_type is not MISSING and result_type != "complete":
        raise ValueError(error_message)
    if type(content_blocks) not in (list, tuple) or not content_blocks:
        raise ValueError(error_message)
    texts = []
    for block in content_blocks:
        if type(block) is dict:
            block_type, block_text = block.get("type"), block.get("text")
        else:
            block_type, block_text = getattr(block, "type", None), getattr(block, "text", None)
        if block_type != "text" or type(block_text) is not str:
            raise ValueError(error_message)
        texts.append(block_text)
    if transform is not None:
        content = transform(texts)
        if type(content) is not str:
            raise TypeError("The answer transform must return str")
    else:
        content = texts[0] if len(texts) == 1 else [{"type": "text", "text": text} for text in texts]
    message = {"role": "tool"}
    if tool_call_id is not None:
        message["tool_call_id"] = tool_call_id
    message["content"] = content
    return message


def _is_closeable_async_iterator(native):
    try:
        return isinstance(native, AsyncIterator) and callable(getattr(native, "aclose", None))
    except Exception:
        return False


def _content_key(message):
    if type(message) is not dict or "content" not in message:
        return (False, None)
    content = message["content"]
    try:
        return (True, json.dumps(copy_json(content), sort_keys=True,
                                 ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    except (ValueError, TypeError, RecursionError):
        return (False, id(content))


class _ObservedSyncStream:
    """Delegate synchronous stream reads and cleanup to StreamCapture."""
    def __init__(self, native, call, *, representation="openai_chat_stream/1",
                 tool_terminal_reasons=frozenset(("tool_calls",))):
        from .integrations._model_stream import StreamCapture
        self._native = native
        self._capture = StreamCapture(
            call, representation=representation,
            tool_terminal_reasons=tool_terminal_reasons,
        )

    @property
    def response(self):
        return self._native.response

    def __iter__(self):
        return self

    def __next__(self):
        try:
            chunk = next(self._native)
        except StopIteration:
            self._capture.finish("complete")
            raise
        except asyncio.CancelledError:
            self._capture.finish("cancelled")
            raise
        except BaseException:
            self._capture.finish("error")
            raise
        self._capture.consume(chunk)
        return chunk

    def _close_native(self, *, state="partial"):
        closer = getattr(self._native, "close", None)
        if not callable(closer):
            self._capture.finish(state)
            return None
        try:
            result = closer()
        except asyncio.CancelledError:
            self._capture.finish("cancelled")
            raise
        except BaseException:
            self._capture.finish("error")
            raise
        self._capture.finish(state)
        return result

    def close(self):
        return self._close_native(state="partial")

    def __enter__(self):
        enter = getattr(self._native, "__enter__", None)
        if not callable(enter):
            return self
        try:
            enter()
        except asyncio.CancelledError:
            self._capture.finish("cancelled")
            raise
        except BaseException:
            self._capture.finish("error")
            raise
        return self

    def __exit__(self, exc_type, exc, traceback):
        state = (
            "cancelled"
            if isinstance(exc, asyncio.CancelledError)
            or (exc_type is not None and issubclass(exc_type, asyncio.CancelledError))
            else "partial"
        )
        exit_fn = getattr(self._native, "__exit__", None)
        if not callable(exit_fn):
            self._close_native(state=state)
            return None
        try:
            result = exit_fn(exc_type, exc, traceback)
        except asyncio.CancelledError:
            self._capture.finish("cancelled")
            raise
        except BaseException:
            self._capture.finish("error")
            raise
        self._capture.finish(state)
        return result


class _ObservedAsyncIterator:
    """Delegate closeable async iterator reads and cleanup to StreamCapture."""
    def __init__(self, native, call, *, representation="openai_chat_stream/1",
                 tool_terminal_reasons=frozenset(("tool_calls",))):
        from .integrations._model_stream import StreamCapture
        self._native = native
        self._capture = StreamCapture(
            call, representation=representation,
            tool_terminal_reasons=tool_terminal_reasons,
        )

    @property
    def response(self):
        return self._native.response

    def __aiter__(self):
        return self

    async def __anext__(self):
        from .integrations._model_stream import read_chunk
        return await read_chunk(self._native, self._capture)

    async def aclose(self):
        from .integrations._model_stream import cleanup_stream
        return await cleanup_stream(self._capture, self._native.aclose)

    async def close(self):
        return await self.aclose()

    async def __aenter__(self):
        enter = getattr(self._native, "__aenter__", None)
        if not callable(enter):
            return self
        try:
            await enter()
        except asyncio.CancelledError:
            self._capture.finish("cancelled")
            raise
        except BaseException:
            self._capture.finish("error")
            raise
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        from .integrations._model_stream import cleanup_stream
        if isinstance(exc, asyncio.CancelledError) or (
            exc_type is not None and issubclass(exc_type, asyncio.CancelledError)
        ):
            state = "cancelled"
        elif exc_type is not None:
            state = "error"
        else:
            state = "partial"
        exit_fn = getattr(self._native, "__aexit__", None)
        if callable(exit_fn):
            return await cleanup_stream(self._capture, exit_fn, exc_type, exc, traceback, state=state)
        return await cleanup_stream(self._capture, self._native.aclose, state=state)


class IntegrationError(ValueError):
    """Actionable facade misuse, raised only by explicit strict mode."""
    def __init__(self, reason, hint):
        self.reason, self.hint = reason, hint
        super().__init__(reason + ": " + hint)


def _accepted(receipt):
    return receipt is not None and receipt.status == "accepted"


def _text_paths(content):
    if type(content) is str:
        return [""]
    if type(content) is list and all(type(block) is dict and block.get("type") == "text"
                                   and type(block.get("text")) is str for block in content):
        return ["/" + str(i) + "/text" for i in range(len(content))]
    return None


def _cleanup(context, variable, token, owner, exc):
    """Always release local context, without replacing an existing host error."""
    try:
        if context is not None:
            context.__exit__(*exc)
    except Exception:
        owner._note("cleanup_failed", "Keep context entry and exit in the same task; inspect recorder health.",
                    misuse=exc[0] is None)
    finally:
        if token is not None:
            try:
                variable.reset(token)
            except (ValueError, RuntimeError):
                owner._note("context_cleanup_failed", "Enter and exit each context once in the same task.",
                            misuse=exc[0] is None)


class AgentRecorder:
    """Configure a recording destination and start it in the host worker.

    Defaults to ``"evidattice.sqlite"`` with ``capture="content"`` and
    ``all_model_calls_recorded=True``. Use an explicit file or a directory
    (resolved to ``<dir>/evidattice.sqlite``). ``None`` or ``enabled=False``
    disables recording without creating files. Existing verified Evidattice
    databases append by default (``mode="append"``); ``mode="exclusive"``
    refuses existing files and ``mode="overwrite"`` resets a verified database
    in place. Set ``all_model_calls_recorded=False`` when the host captures
    only part of its model traffic. A ``with`` block starts and closes the
    recorder.
    """
    def __init__(self, path="evidattice.sqlite", *, capture="content", comparisons=True,
                 all_model_calls_recorded=True, enabled=True, strict=False, binding_limit=1024,
                 prepared_byte_limit=1048576, key_byte_limit=256, limits=None,
                 environment=None, retention_policy=None, mode="append"):
        if type(mode) is not str or mode not in ("append", "exclusive", "overwrite"):
            raise ValueError("mode must be append, exclusive or overwrite")
        for name, value in (("strict", strict),
                            ("all_model_calls_recorded", all_model_calls_recorded),
                            ("enabled", enabled)):
            if type(value) is not bool:
                raise ValueError(name + " must be boolean")
        for name, value in (("binding_limit", binding_limit),
                            ("prepared_byte_limit", prepared_byte_limit),
                            ("key_byte_limit", key_byte_limit)):
            if type(value) is not int or value < 1:
                raise ValueError(name + " must be a positive integer")
        self.enabled = enabled
        self.path = None if not enabled else path
        self.strict = strict
        self._destination = None if not enabled else path
        self._retention_policy = validate_retention_policy(retention_policy)
        self.binding_limit, self.prepared_byte_limit = binding_limit, prepared_byte_limit
        self.key_byte_limit = key_byte_limit
        self._options = dict(capture=capture, comparisons=comparisons, limits=limits,
                             environment=environment, mode=mode,
                             coverage={"producers": {"host": "easy.host", "model": "easy.model",
                                                     "mcp": "easy.mcp"},
                                       "model_complete": all_model_calls_recorded})
        self._recorder = None
        self._started = False
        self._generation = 0
        self._pid = os.getpid()
        self._conversations = weakref.WeakSet()
        self._notes = {}

    @property
    def run_id(self):
        """Return the active or most recently closed run ID, or ``None`` if disabled or unstarted."""
        return None if self._recorder is None else self._recorder.run_id

    @property
    def diagnostics(self):
        """Return local integration notes with their reason, hint, and count."""
        return tuple(dict(reason=reason, **entry) for reason, entry in self._notes.items())

    def _note(self, reason, hint, *, misuse=False):
        # Reasons are internal constants; neither prompts nor native errors enter this map.
        fresh = {"count": 0, "hint": hint}
        item = self._notes.setdefault(reason, fresh)
        item["count"] = min(item["count"] + 1, 2 ** 63 - 1)
        if item is fresh and self.enabled and self._destination is not None:
            # Once per reason for a recorder that was meant to record; a disabled one stays silent.
            # setdefault keeps one entry per reason, so only the thread whose entry was stored logs.
            emit(_logger, logging.WARNING, "integration_note reason=%s", reason)
        if misuse and self.strict:
            raise IntegrationError(reason, hint)

    def _live(self):
        return self._started and os.getpid() == self._pid

    def start(self, path=MISSING):
        """Start explicitly; directory destinations resolve to ``<dir>/evidattice.sqlite``.

        ``path`` preserves explicit file values; directory mode exposes the
        resolved absolute ``evidattice.sqlite`` file.
        An explicit replacement destination (including disabled ``None``) is kept
        for later starts.
        """
        if self._started:
            self._note("already_started", "Close the recorder before starting another run.", misuse=True)
            return self
        if path is not MISSING:
            self._destination = path
        self._pid = os.getpid()
        self._generation += 1
        destination = (None if (not self.enabled or self._destination is None)
                       else resolve_recording_path(self._destination))
        recorder = None if destination is None else Recorder(destination, **self._options)
        self._recorder, self.path = recorder, destination
        self._started = True
        return self

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, traceback):
        try:
            self.close()
        except Exception:
            if exc_type is None:
                raise
            self._note("cleanup_failed", "The original host error is preserved; inspect recorder health separately.")
        return False

    def conversation(self, name, *, is_tool_message=None, key=None):
        """Return a named history ledger with optional tool-message and stable-key callbacks."""
        conv = Conversation(self, name, is_tool_message, key)
        self._conversations.add(conv)
        return conv

    def mcp(self, native, *, name="tools", kind=None):
        """Return a handle that observes a host-owned MCP client or session.

        By default (``kind=None``), inspects the native method signatures to
        choose ``"client"``, ``"session"``, or ``"session_legacy"``. Pass an
        explicit ``kind`` to override detection. The host keeps its client
        lifecycle and receives the native results.
        """
        if kind is not None and (type(kind) is not str or kind not in _MCP_KINDS):
            raise ValueError("kind must be None, client, session or session_legacy")
        validate_label(name, "name")
        resolved = _detect_mcp_kind(native) if kind is None else kind
        return _MCP(self, native, name, resolved)

    def _retention(self, kind, payload, context, *, request_paths=None):
        if self._retention_policy is None or payload is MISSING:
            return None
        evidence = EvidenceBase()
        value = policy_retention(
            evidence, self._retention_policy, kind, payload, context,
            request_paths=request_paths,
        )
        if evidence.losses:
            self._note("retention_unavailable", "Correct the retention callback; failed policy capture omits content.")
        return value

    def _observe(self, kind, scope, payload=MISSING, **facts):
        if not self._live() or self._recorder is None or scope is None:
            return None
        if self._retention_policy is not None and payload is not MISSING:
            context = {field: facts[field] for field in ("name", "provider_ref", "instance_id")
                       if facts.get(field) is not None}
            request_paths = (
                (facts["message_path"], facts.get("field_paths", []))
                if kind == "model.request" and facts.get("message_path") is not None
                else None
            )
            facts["retention"] = self._retention(kind, payload, context, request_paths=request_paths)
        receipt = self._recorder.observe(kind, scope=scope, payload=payload, facts=facts)
        if not _accepted(receipt):
            # A rejected turn intentionally installs a disabled scope. Its
            # downstream invalid_scope receipts are capture loss, not host misuse.
            misuse = receipt.reason in ("invalid_input", "unavailable_boundary") or (
                receipt.reason == "invalid_scope" and not scope._disabled)
            self._note("capture_unavailable", "Inspect recorder health and integration diagnostics; "
                       "a rejected observation cannot identify a selected result.", misuse=misuse)
        return receipt

    def _invalidate(self):
        if os.getpid() != self._pid:
            return
        for conv in tuple(self._conversations):
            conv.close()
        self._conversations.clear()
        self._started = False
        self._generation += 1

    def close(self, timeout=5.0):
        """Release conversation history and close the recorder with an optional ``timeout``.

        Return the close receipt, or ``None`` when no recorder was initialized.
        """
        timeout = timeout_seconds(timeout)
        self._invalidate()
        return None if self._recorder is None else self._recorder.close(timeout=timeout)

    async def aclose(self, timeout=5.0):
        """Await a close receipt with an optional ``timeout``, or return ``None``."""
        timeout = timeout_seconds(timeout)
        self._invalidate()
        return None if self._recorder is None else await self._recorder.aclose(timeout=timeout)

    def health(self):
        """Return recorder health and queue usage, or ``None`` if uninitialized."""
        return None if self._recorder is None else self._recorder.health()

    def finalize(self, timeout=5.0):
        """Retry finalization after the writer stops, or return ``None`` if uninitialized."""
        timeout = timeout_seconds(timeout)
        return None if self._recorder is None else self._recorder.finalize(timeout=timeout)


@dataclass
class _Binding:
    message: object
    decision: object
    result: object
    prepared: object = None
    content: object = MISSING
    byte_count: int = 0
    reason: str | None = None
    local: bool = False
    comparable: bool = False
    tool_call_id: str | None = None


class Conversation:
    """Track submitted tool answers across a host conversation.

    Get a handle from ``AgentRecorder.conversation()``. A ``with`` block closes
    the ledger on exit.
    """
    def __init__(self, owner, name, predicate, key):
        if type(name) is not str or not name or len(name.encode("utf-8")) > 256:
            raise ValueError("conversation name must be a nonempty string of at most 256 UTF-8 bytes")
        for label, callback in (("is_tool_message", predicate), ("key", key)):
            if callback is not None and (not callable(callback) or inspect.iscoroutinefunction(callback)
                                         or inspect.isasyncgenfunction(callback)):
                raise ValueError(label + " must be a synchronous callable")
        self.owner, self.name, self._predicate, self._key = owner, name, predicate, key
        self._generation = owner._generation
        self._bindings, self._prepared_bytes = {}, 0
        self._closed, self._turn = False, None

    @property
    def binding_count(self):
        """Number of retained answer bindings in this conversation."""
        return sum(1 for key in self._bindings if key[0] != "tool_call_id")

    @property
    def prepared_bytes(self):
        """Bytes retained for tool answers declared as prepared."""
        return self._prepared_bytes

    def _valid(self, *, misuse=False):
        valid = (not self._closed and self.owner._live()
                 and self._generation == self.owner._generation)
        if not valid:
            self.owner._note("conversation_unavailable", "Start in the worker, then create a new "
                             "conversation for this run; replayed answers need new explicit bindings.",
                             misuse=misuse)
        return valid

    def close(self):
        """Clear this conversation's bindings and close its handle."""
        self._bindings.clear()
        self._prepared_bytes = 0
        self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def turn(self, prompt, *, conditions=None, dataset_item_id=None, repeat_index=None):
        """Wrap a host turn with its JSON prompt and optional conditions, dataset and repeat metadata."""
        return _Turn(self, prompt, conditions, dataset_item_id, repeat_index)

    def model_call(self, payload, *, message_keys=None, create=None, name="model", record_usage=False):
        """Observe submitted arguments and optional stable keys for their messages.

        For manual JSON, submit the exposed response with ``call.done()``.
        With ``create=client.chat.completions.create``, await ``call.create()``
        to receive the native response or stream.
        """
        return _Model(self, payload, message_keys, create, name, record_usage)

    def host_call(self, name, arguments):
        """Return a choice for a host-selected tool name and its JSON arguments."""
        return _Choice(self, name, arguments, None, self._current_scope())

    def _current_scope(self):
        turn = _TURN.get()
        # An unavailable conversation is the cause to report; its turn cannot be the missing step.
        if not self._valid(misuse=True):
            return None
        if turn is self._turn and turn is not None and not turn.closed:
            return turn.scope
        self.owner._note("turn_required", "Use this conversation's turn context around native work.", misuse=True)
        return None

    def _valid_key(self, key):
        try:
            return type(key) is str and bool(key) and len(key.encode("utf-8")) <= self.owner.key_byte_limit
        except UnicodeError:
            return False

    def _address(self, message, key, *, require_key=True):
        if key is MISSING and self._key is not None:
            try:
                key = self._key(message)
            except Exception:
                self.owner._note("binding_key_invalid", "The key callback must return a bounded stable string.", misuse=True)
                return None
            if key is None:
                if require_key:
                    self.owner._note("binding_key_missing", "The configured key callback could not resolve this message; supply its stable key explicitly.")
                    return None
                return ("absent", None)
        if key is MISSING or key is None:
            return ("identity", id(message))
        if not self._valid_key(key):
            self.owner._note("binding_key_invalid", "Supply a nonempty stable string within key_byte_limit.", misuse=True)
            return None
        return ("key", key)

    def _bind(self, attempt, message, prepared, key):
        if not self._valid():
            return message
        if self.owner._recorder is None:
            return message
        address = self._address(message, key, require_key=True)
        if address is None:
            return message
        reason = None
        decision, result = attempt.choice.receipt, attempt._single
        if attempt._count != 1:
            reason = "attempt_ambiguous"
            self.owner._note(reason, "Use one choice.run() per actual invocation and bind the selected attempt.", misuse=True)
        elif not _accepted(decision) or not _accepted(result):
            reason = "capture_unavailable"
            self.owner._note(reason, "The selected attempt lacks admitted evidence; do not substitute an earlier result.")
        auto_tc = (
            message.get("tool_call_id")
            if key is MISSING and self._key is None and address[0] == "identity" and type(message) is dict
            else None
        )
        if not self._valid_key(auto_tc):
            auto_tc = None
        entry = _Binding(message if address[0] == "identity" else None, decision, result,
                         reason=reason, local=attempt.local,
                         comparable=not attempt.local or attempt._comparable,
                         tool_call_id=auto_tc)
        previous = self._bindings.get(address)
        if previous is not None:
            if previous.reason == "binding_conflict" or (previous.decision, previous.result) != (decision, result):
                self._prepared_bytes -= previous.byte_count
                self._bindings[address] = _Binding(previous.message, None, None, reason="binding_conflict",
                                                   tool_call_id=previous.tool_call_id)
                if previous.tool_call_id is not None:
                    self._bindings[("tool_call_id", previous.tool_call_id)] = _Binding(
                        None, None, None, reason="binding_conflict")
                if auto_tc is not None and auto_tc != previous.tool_call_id:
                    prev_tc = self._bindings.get(("tool_call_id", auto_tc))
                    if prev_tc is not None and (prev_tc.reason == "binding_conflict"
                                                or (prev_tc.decision, prev_tc.result) != (decision, result)):
                        self._bindings[("tool_call_id", auto_tc)] = _Binding(
                            None, None, None, reason="binding_conflict")
                self.owner._note("binding_conflict", "Use a distinct stable key or message object for each selected occurrence.", misuse=True)
            return message
        if self.binding_count >= self.owner.binding_limit:
            if auto_tc is not None and ("tool_call_id", auto_tc) in self._bindings:
                self._bindings[("tool_call_id", auto_tc)] = _Binding(None, None, None, reason="binding_limit")
            self.owner._note("binding_limit", "Close completed conversations or increase binding_limit; new answers remain unknown.", misuse=True)
            return message
        if prepared:
            try:
                content = copy_json(message["content"]) if type(message) is dict else MISSING
                paths = _text_paths(content)
                if paths is None:
                    raise ValueError("unsupported content")
                size = len(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
                self.owner._note("prepared_content_unavailable", "Use string content or ordinary text blocks for prepared=True.", misuse=True)
            else:
                if size + self._prepared_bytes > self.owner.prepared_byte_limit:
                    self.owner._note("prepared_limit", "Increase prepared_byte_limit or bind without a prepared snapshot.", misuse=True)
                elif _accepted(result):
                    receipt = self.owner._observe("host.tool_result", attempt.scope, content,
                        sources=[{"event_id": result.event_id, "slot": "payload", "pointer": ""}], text_paths=paths)
                    if _accepted(receipt):
                        entry.prepared, entry.content, entry.byte_count = receipt, content, size
                        self._prepared_bytes += size
        self._bindings[address] = entry
        if auto_tc is not None:
            tc_addr = ("tool_call_id", auto_tc)
            prev_tc = self._bindings.get(tc_addr)
            if prev_tc is not None:
                if prev_tc.reason == "binding_conflict" or (prev_tc.decision, prev_tc.result) != (decision, result):
                    self._bindings[tc_addr] = _Binding(None, None, None, reason="binding_conflict")
                    self.owner._note("binding_conflict", "Use a distinct stable key or message object for each selected occurrence.", misuse=True)
            else:
                self._bindings[tc_addr] = _Binding(
                    None, entry.decision, entry.result,
                    prepared=entry.prepared, content=entry.content, byte_count=0,
                    reason=entry.reason, local=entry.local, comparable=entry.comparable,
                    tool_call_id=auto_tc,
                )
        return message

    def _annotations(self, payload, keys):
        messages = payload.get("messages") if type(payload) is dict else None
        if type(messages) is not list:
            self.owner._note("messages_unavailable", "Pass an ordinary JSON payload with an ordered messages list.", misuse=True)
            return None, []
        if keys is not None and (type(keys) not in (list, tuple) or len(keys) != len(messages)):
            self.owner._note("binding_keys_invalid", "message_keys must have one entry per submitted message.", misuse=True)
            keys = [False] * len(messages)
        valid = self._valid()
        use_tc_fallback = valid and keys is None and self._key is None
        resolved = []
        claimed_tc = {}
        for index, message in enumerate(messages):
            reason = None
            tool_message = type(message) is dict and message.get("role") == "tool"
            if self._predicate is not None:
                try:
                    identified = bool(self._predicate(message))
                    tool_message = tool_message or identified
                except Exception:
                    reason = "tool_message_predicate_failed"
                    self.owner._note(reason, "The host predicate must identify tool answers without raising.", misuse=True)
            address = self._address(message, MISSING if keys is None else keys[index],
                                    require_key=tool_message)
            entry = self._bindings.get(address) if valid and address is not None else None
            tc_id = None
            if use_tc_fallback and type(message) is dict:
                candidate_tc = message.get("tool_call_id")
                if self._valid_key(candidate_tc):
                    if entry is not None:
                        claimed_tc.setdefault(candidate_tc, set()).add(_content_key(message))
                    elif tool_message:
                        tc_id = candidate_tc
            resolved.append((index, message, reason, tool_message, address, entry, tc_id))
        annotations, insertions = [], []
        for index, message, reason, tool_message, address, entry, tc_id in resolved:
            if entry is None and tc_id is not None:
                fallback = self._bindings.get(("tool_call_id", tc_id))
                if fallback is not None:
                    if fallback.reason is not None:
                        entry = fallback
                    else:
                        content_key = _content_key(message)
                        prior_contents = claimed_tc.get(tc_id)
                        if prior_contents and any(other != content_key for other in prior_contents):
                            reason = reason or "binding_conflict"
                        else:
                            claimed_tc.setdefault(tc_id, set()).add(content_key)
                            entry = fallback
            annotation = {"bindings": [], "unresolved": [], "complete": True}
            if entry is not None:
                reason = reason or entry.reason
                if reason is None:
                    annotation["bindings"] = [{"decision_event_id": entry.decision.event_id,
                        "result_event_id": entry.result.event_id if (entry.comparable or entry.prepared is not None) else None, "pointer": "/content",
                        "text_paths": _text_paths(message.get("content")) if type(message) is dict else None}]
                if entry.prepared is not None:
                    insertions.append({"source_event_id": entry.prepared.event_id,
                                       "target_pointer": "/messages/" + str(index) + "/content",
                                       "content": entry.content})
            elif tool_message or (address is not None and address[0] == "key") or address is None:
                reason = reason or "binding_key_missing"
            if reason:
                pointer = "/content" if type(message) is dict and "content" in message else ""
                annotation.update(bindings=None, unresolved=[{"pointer": pointer, "reason": reason}])
            annotations.append(annotation)
        return annotations, insertions


class _Turn:
    """Synchronous context for a host application turn."""

    def __init__(self, conv, prompt, conditions=None, dataset_item_id=None, repeat_index=None):
        self.conv, self.prompt = conv, prompt
        self.conditions = conditions
        self.dataset_item_id, self.repeat_index = dataset_item_id, repeat_index
        self.scope = self.context = self.token = None
        self.closed = False

    def __enter__(self):
        conv = self.conv
        if conv._turn is not None:
            conv.owner._note("overlapping_turns", "Use a separate conversation for concurrent turns.", misuse=True)
            self.token = _TURN.set(self)
            return self
        self.token = _TURN.set(self)
        if not conv._valid():
            return self
        conv._turn = self
        rec = conv.owner._recorder
        if rec is not None:
            retention = conv.owner._retention("turn.start", self.prompt, {"conversation_id": conv.name})
            self.context = rec.turn(self.prompt, conversation_id=conv.name,
                                    conditions=self.conditions,
                                    dataset_item_id=self.dataset_item_id, repeat_index=self.repeat_index,
                                    retention=retention)
            self.context.__enter__()
            self.scope = rec.capture_scope()
        return self

    def __exit__(self, *exc):
        self.closed = True
        try:
            _cleanup(self.context, _TURN, self.token, self.conv.owner, exc)
        finally:
            if self.conv._turn is self:
                self.conv._turn = None
        return False


class _Model:
    """Synchronous context for a manual or native model call."""

    def __init__(self, conv, payload, keys, create, name, record_usage):
        validate_label(name, "name")
        if type(record_usage) is not bool:
            raise ValueError("record_usage must be boolean")
        if create is not None and not callable(create):
            raise ValueError("create must be the native callable")
        self.conv, self.payload, self.keys = conv, payload, keys
        self.native, self.name, self.record_usage = create, name, record_usage
        self.scope = self.request = self.evidence = None
        self._done = self._entered = self._created = False
        self._closed = False
        self._streaming = False
        self._turn = None
        self.annotations, self.insertions = None, []
        self._manual_decisions = []
        self._pre_done_choices = []
        self._claimed_manual = set()

    @property
    def tool_calls(self):
        """Return observed native or manual tool calls assembled for this model call."""
        if self.evidence is not None:
            return self.evidence.decisions
        return tuple(self._manual_decisions)

    def __enter__(self):
        self._entered = True
        self._turn = _TURN.get()
        self.scope = self.conv._current_scope()
        if self.native is None:
            self.annotations, self.insertions = self.conv._annotations(self.payload, self.keys)
            facts = {"message_path": "/messages", "messages": self.annotations,
                     "insertions": self.insertions}
            if type(self.payload) is dict and "tools" in self.payload:
                facts.update(field_paths=["/tools"], catalog_path="/tools")
            self.request = self.conv.owner._observe("model.request", self.scope, self.payload, **facts)
        return self

    def __exit__(self, exc_type, exc, traceback):
        self._closed = True
        if self.native is None and not self._done:
            try:
                self._terminal(MISSING, "partial" if exc_type is None else
                               "cancelled" if exc_type.__name__ == "CancelledError" else "error")
            except Exception:
                if exc_type is None:
                    raise
        elif self.native is not None and not self._created and exc_type is None:
            self.conv.owner._note(
                "model_create_missing",
                "Call call.create() inside the model_call context when create= is supplied.",
                misuse=True,
            )
        return False

    def _terminal(self, payload, state):
        self._done = True
        self.conv.owner._observe("model.response", self.scope, payload, state=state,
                                 model_call_id=self.request.model_call_id if _accepted(self.request) else None)

    def _record_manual_decisions(self, response, tool_calls):
        extracted = _extract_manual_tool_calls(response, tool_calls)
        if not extracted:
            return
        from .integrations._model_capture import ModelDecision

        used_pre = set()
        model_call_id = self.request.model_call_id if _accepted(self.request) else None
        for c_idx, t_idx, provider_ref, fn_name, fn_args, decision_args, args_raw in extracted:
            reused_idx = None
            if provider_ref is not None:
                for pre_idx, (_, pre_name, pre_args, pre_ref) in enumerate(self._pre_done_choices):
                    if pre_idx not in used_pre and pre_ref == provider_ref:
                        reused_idx = pre_idx
                        break
            if reused_idx is None:
                for pre_idx, (_, pre_name, pre_args, pre_ref) in enumerate(self._pre_done_choices):
                    if (pre_idx not in used_pre and pre_name == fn_name
                            and _json_equal(pre_args, fn_args)
                            and (pre_ref is None or provider_ref is None or pre_ref == provider_ref)):
                        reused_idx = pre_idx
                        break
            if reused_idx is not None:
                used_pre.add(reused_idx)
                receipt = self._pre_done_choices[reused_idx][0]
                self._claimed_manual.add(len(self._manual_decisions))
            else:
                facts = {"name": fn_name, "model_call_id": model_call_id}
                if provider_ref is not None:
                    facts["provider_ref"] = provider_ref
                if decision_args is None and type(args_raw) is str:
                    try:
                        args_raw.encode("utf-8")
                    except UnicodeError:
                        payload = MISSING
                    else:
                        payload = {"arguments_raw": args_raw}
                elif fn_args is MISSING:
                    payload = MISSING
                else:
                    payload = {"arguments": fn_args}
                receipt = self.conv.owner._observe(
                    "model.tool_call", self.scope, payload, **facts,
                )
            self._manual_decisions.append(ModelDecision(
                c_idx, t_idx, provider_ref, receipt,
                name=fn_name, arguments_raw=args_raw, arguments=decision_args,
            ))

    def _match_manual_choice(self, candidate, fn_name, fn_args, *, choice_index=None, tool_index=None,
                             provider_ref=None):
        if not self._manual_decisions:
            return None
        if choice_index is not None or tool_index is not None:
            if all(type(index) is int and index >= 0 for index in (choice_index, tool_index)):
                matches = [
                    (idx, item) for idx, item in enumerate(self._manual_decisions)
                    if item.choice_index == choice_index and item.tool_index == tool_index
                ]
                if len(matches) == 1:
                    idx, item = matches[0]
                    self._claimed_manual.add(idx)
                    return item
            return None
        for idx, item in enumerate(self._manual_decisions):
            if candidate is item:
                self._claimed_manual.add(idx)
                return item
        if provider_ref is not None:
            matches = [
                (idx, item) for idx, item in enumerate(self._manual_decisions)
                if item.provider_ref == provider_ref
            ]
            if len(matches) == 1:
                idx, item = matches[0]
                self._claimed_manual.add(idx)
                return item
        for idx, item in enumerate(self._manual_decisions):
            if idx in self._claimed_manual:
                continue
            if (item.name == fn_name
                    and (_json_equal(item.arguments, fn_args)
                         or _json_equal(_decision_arguments(item), fn_args))
                    and (item.provider_ref is None or provider_ref is None or item.provider_ref == provider_ref)):
                self._claimed_manual.add(idx)
                return item
        return None

    def done(self, response, *, tool_calls=None):
        """Record the manual JSON response (and any structured tool calls) and return the same response."""
        if tool_calls is not None and type(tool_calls) not in (list, tuple):
            raise ValueError("tool_calls must be a list, tuple, or None")
        if self._done or not self._entered or self.native is not None:
            self.conv.owner._note("model_completion_invalid", "Call done once inside a manual model_call context.", misuse=True)
            return response
        self._record_manual_decisions(response, tool_calls)
        self._terminal(_normalize_local_payload(response), "complete")
        return response

    def _note_model_losses(self, receipt=None):
        if self.evidence is not None and (self.evidence.losses or not _accepted(receipt)):
            self.conv.owner._note(
                "capture_unavailable",
                "Native model work completed or raised independently; inspect health and model diagnostics for capture loss.",
            )

    def create(self):
        """Invoke or return the awaitable native call with its SDK response or stream."""
        if self.native is None:
            raise IntegrationError("model_create_invalid", "Set create=the native method and call create once inside its context.")
        if self._created or not self._entered or self._closed:
            self.conv.owner._note("model_create_invalid", "Call create once inside its model_call context.", misuse=True)
            self.evidence = None
            return self.native(**self.payload)
        self._created = True
        # Native **kwargs bind their top-level values at factory invocation.
        # Borrow nested objects so mutations remain visible exactly as to the SDK.
        payload = {**self.payload}
        if self.conv.owner._recorder is None or not self.conv.owner._live():
            return self.native(**payload)
        rec, generation = self.conv.owner._recorder, self.conv.owner._generation
        is_anyllm = _is_anyllm_callable(self.native)
        if _is_async_callable(self.native):
            async def execute():
                if not self.conv._valid() or generation != self.conv.owner._generation:
                    return await self.native(**payload)
                if is_anyllm:
                    from .integrations.anyllm_ollama import ModelEvidence, wrap_model
                    self.evidence = ModelEvidence()
                    annotations, insertions = self.conv._annotations(payload, self.keys)
                    scope = self.scope if self._turn is not None and not self._turn.closed else None
                    create = wrap_model(_Scoped(rec, scope, on_terminal=self._note_model_losses),
                                        self.native, instance_id=self.name,
                                        record_usage=self.record_usage,
                                        retention_policy=self.conv.owner._retention_policy)
                else:
                    from .integrations.openai_chat import ModelEvidence, wrap_model
                    self.evidence = ModelEvidence()
                    annotations, insertions = self.conv._annotations(payload, self.keys)
                    scope = self.scope if self._turn is not None and not self._turn.closed else None
                    create = wrap_model(_Scoped(rec, scope, on_terminal=self._note_model_losses),
                                        self.native, instance_id=self.name,
                                        record_usage=self.record_usage,
                                        retention_policy=self.conv.owner._retention_policy)
                result = await create(evidence=self.evidence, annotations=annotations,
                                      insertions=insertions, **payload)
                if hasattr(result, "_capture"):
                    self._streaming = True
                return result
            return execute()
        if not self.conv._valid():
            return self.native(**payload)
        stream_type = None
        if not is_anyllm and sys.modules.get("openai") is not None:
            try:
                from openai import Stream as stream_type
            except ImportError:
                stream_type = None
        if is_anyllm:
            try:
                from .integrations.anyllm_ollama import (
                    ModelCall,
                    ModelEvidence,
                    _TOOL_TERMINAL_REASONS as tool_terminal_reasons,
                    _submitted_sync_body as body_builder,
                )
            except ImportError:
                from .integrations._model_capture import (
                    ModelCall,
                    ModelEvidence,
                    submitted_anyllm_body as body_builder,
                )
                tool_terminal_reasons = frozenset(("stop", "tool_calls"))
            stream_repr = "anyllm_ollama_stream/1"
        else:
            from .integrations._model_capture import ModelCall, ModelEvidence, submitted_body as body_builder
            tool_terminal_reasons = frozenset(("tool_calls",))
            stream_repr = "openai_chat_stream/1"
        inspect.signature(self.native).bind(**payload)
        self.evidence = ModelEvidence()
        self.evidence._claimed = True
        annotations, insertions = self.conv._annotations(payload, self.keys)
        scope = self.scope if self._turn is not None and not self._turn.closed else None
        call = ModelCall(_Scoped(rec, scope, on_terminal=self._note_model_losses),
                         scope, self.name, self.evidence,
                         retention_policy=self.conv.owner._retention_policy,
                         record_usage=self.record_usage)
        call.request(payload, annotations, insertions, body_builder=body_builder)
        try:
            native = self.native(**payload)
        except asyncio.CancelledError:
            call.terminal(state="cancelled")
            raise
        except BaseException:
            call.terminal(state="error")
            raise
        if inspect.isawaitable(native):
            async def finish_awaitable():
                try:
                    resolved = await native
                except asyncio.CancelledError:
                    call.terminal(state="cancelled")
                    raise
                except BaseException:
                    call.terminal(state="error")
                    raise
                async_stream_type = None
                if not is_anyllm and sys.modules.get("openai") is not None:
                    try:
                        from openai import AsyncStream as async_stream_type
                    except ImportError:
                        async_stream_type = None
                if async_stream_type is not None and isinstance(resolved, async_stream_type):
                    from .integrations._model_stream import ObservedStream
                    self._streaming = True
                    return ObservedStream(resolved, call)
                resolved_mod = getattr(type(resolved), "__module__", None)
                resolved_anyllm = is_anyllm or (
                    isinstance(resolved_mod, str)
                    and (resolved_mod == "any_llm" or resolved_mod.startswith("any_llm."))
                )
                resolved_reasons = (
                    frozenset(("stop", "tool_calls")) if resolved_anyllm else tool_terminal_reasons
                )
                resolved_repr = "anyllm_ollama_stream/1" if resolved_anyllm else stream_repr
                if _is_closeable_async_iterator(resolved):
                    self._streaming = True
                    return _ObservedAsyncIterator(
                        resolved, call,
                        representation=resolved_repr,
                        tool_terminal_reasons=resolved_reasons,
                    )
                call.normal(resolved, tool_terminal_reasons=resolved_reasons)
                return resolved
            return finish_awaitable()
        if ((stream_type is not None and isinstance(native, stream_type))
                or (is_anyllm and isinstance(native, Iterator))):
            self._streaming = True
            return _ObservedSyncStream(
                native, call,
                representation=stream_repr,
                tool_terminal_reasons=tool_terminal_reasons,
            )
        call.normal(native, tool_terminal_reasons=tool_terminal_reasons)
        return native

    def _stream_pending(self):
        return (
            (self._streaming or (self._created and type(self.payload) is dict and self.payload.get("stream") is True))
            and (self.evidence is None or self.evidence.response is None)
        )

    def _note_unavailable_choice(self):
        if self._stream_pending():
            self.conv.owner._note(
                "capture_unavailable",
                "Stream decisions have not arrived yet; consume the stream through its finishing chunk before calling call.choice().",
            )
        else:
            self.conv.owner._note(
                "capture_unavailable",
                "Native choice capture is unavailable or incomplete; preserve host selection and inspect capture health.",
            )

    def _match_indexed_choice(self, choice_index, tool_index):
        valid_indices = all(type(index) is int and index >= 0
                            for index in (choice_index, tool_index))
        if not valid_indices:
            self.conv.owner._note("choice_unavailable", "Supply nonnegative integer choice_index and tool_index from the native response.", misuse=True)
        matches = [] if self.evidence is None or not valid_indices else [item for item in self.evidence.decisions
            if item.choice_index == choice_index and item.tool_index == tool_index]
        if len(matches) == 1:
            return matches[0]
        if valid_indices and self.evidence is not None and _accepted(self.evidence.response) and (
                not self.evidence.losses and set(self.evidence.response.losses) <= {"body_omitted"}):
            # Only a complete observed selection can disprove this position.
            # Disabled, partial or lost capture is not an execution gate.
            self.conv.owner._note("choice_unavailable", "Supply the actual choice_index and tool_index exposed by the native response.", misuse=True)
        elif valid_indices and self.conv.owner._recorder is not None:
            self._note_unavailable_choice()
        return None

    def _match_id_choice(self, tc_id, *, invalid_hint):
        valid_id = type(tc_id) is str and bool(tc_id)
        if not valid_id:
            self.conv.owner._note("choice_unavailable", invalid_hint, misuse=True)
        matches = ([] if self.evidence is None or not valid_id
                   else [item for item in self.evidence.decisions if item.provider_ref == tc_id])
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            self.conv.owner._note(
                "choice_unavailable",
                "Multiple native tool calls share this id; supply choice_index and tool_index to disambiguate.",
                misuse=True,
            )
        elif valid_id and self.evidence is not None and _accepted(self.evidence.response) and (
                not self.evidence.losses and set(self.evidence.response.losses) <= {"body_omitted"}):
            self.conv.owner._note(
                "choice_unavailable",
                "Supply an actual tool call exposed by the native response.",
                misuse=True,
            )
        elif valid_id and self.conv.owner._recorder is not None:
            self._note_unavailable_choice()
        return None

    def choice(self, name, arguments=MISSING, *, raw=None, choice_index=None, tool_index=None,
               tool_call_id=None):
        """Return the host-selected tool choice. Pass an SDK/streamed tool call or name and arguments."""
        receipt = None
        matched = None
        provider_ref = tool_call_id if type(tool_call_id) is str and tool_call_id else None
        has_indices = choice_index is not None or tool_index is not None
        if arguments is MISSING:
            tc_id, fn_name, fn_args, args_need_backfill = _extract_tool_call(name)
            if provider_ref is None and type(tc_id) is str and tc_id:
                provider_ref = tc_id
            if self.native is not None:
                if has_indices:
                    matched = self._match_indexed_choice(choice_index, tool_index)
                elif self.evidence is not None and any(name is item for item in self.evidence.decisions):
                    if tool_call_id is not None and (type(tool_call_id) is not str or not tool_call_id):
                        self.conv.owner._note(
                            "choice_unavailable",
                            "Supply a nonempty tool_call_id string, or supply choice_index and tool_index.",
                            misuse=True,
                        )
                    else:
                        matched = name
                elif tool_call_id is not None:
                    matched = self._match_id_choice(
                        tool_call_id,
                        invalid_hint="Supply a nonempty tool_call_id string, or supply choice_index and tool_index.",
                    )
                else:
                    matched = self._match_id_choice(
                        tc_id,
                        invalid_hint="Pass a native SDK tool call with a valid id, or supply choice_index and tool_index.",
                    )
                if matched is not None:
                    receipt = matched.receipt
                    if provider_ref is None and matched.provider_ref is not None:
                        provider_ref = matched.provider_ref
                    if matched is name:
                        fn_name = matched.name
                        fn_args = _decision_arguments(matched)
                    else:
                        if not (type(fn_name) is str and fn_name) and matched.name is not None:
                            fn_name = matched.name
                        if args_need_backfill and matched.arguments_raw is not None:
                            fn_args = _decision_arguments(matched)
            else:
                if has_indices and not all(type(index) is int and index >= 0 for index in (choice_index, tool_index)):
                    self.conv.owner._note(
                        "choice_unavailable",
                        "Supply nonnegative integer choice_index and tool_index from the response.",
                        misuse=True,
                    )
                    return _Choice(self.conv, fn_name, fn_args, None, self.scope,
                                   turn=self._turn, provider_ref=provider_ref)
                matched = self._match_manual_choice(
                    name, fn_name, fn_args,
                    choice_index=choice_index, tool_index=tool_index, provider_ref=provider_ref,
                )
                if matched is not None:
                    receipt = matched.receipt
                    if provider_ref is None and matched.provider_ref is not None:
                        provider_ref = matched.provider_ref
                    if matched is name:
                        fn_name = matched.name
                        fn_args = _decision_arguments(matched)
                    else:
                        if not (type(fn_name) is str and fn_name) and matched.name is not None:
                            fn_name = matched.name
                        if args_need_backfill and matched.arguments_raw is not None:
                            fn_args = _decision_arguments(matched)
                elif has_indices and self._done:
                    self.conv.owner._note(
                        "choice_unavailable",
                        "Supply the actual choice_index and tool_index exposed by the response.",
                        misuse=True,
                    )
                    return _Choice(self.conv, fn_name, fn_args, None, self.scope,
                                   turn=self._turn, provider_ref=provider_ref)
                elif type(fn_name) is not str or not fn_name:
                    self.conv.owner._note(
                        "choice_unavailable",
                        "Supply a tool call with a valid function name, or pass name and arguments.",
                        misuse=True,
                    )
                else:
                    payload = {"arguments": fn_args}
                    if raw is not None:
                        payload["raw"] = raw
                    facts = {
                        "name": fn_name,
                        "model_call_id": self.request.model_call_id if _accepted(self.request) else None,
                    }
                    if provider_ref is not None:
                        facts["provider_ref"] = provider_ref
                    receipt = self.conv.owner._observe(
                        "model.tool_call", self.scope, payload, **facts,
                    )
                    if not self._done:
                        self._pre_done_choices.append((receipt, fn_name, fn_args, provider_ref))
            return _Choice(self.conv, fn_name, fn_args, receipt, self.scope,
                           turn=self._turn, provider_ref=provider_ref)
        if self.native is not None:
            if has_indices:
                matched = self._match_indexed_choice(choice_index, tool_index)
            elif tool_call_id is not None:
                matched = self._match_id_choice(
                    tool_call_id,
                    invalid_hint="Supply a nonempty tool_call_id string, or supply choice_index and tool_index.",
                )
            else:
                matched = self._match_indexed_choice(choice_index, tool_index)
            if matched is not None:
                receipt = matched.receipt
                if provider_ref is None and matched.provider_ref is not None:
                    provider_ref = matched.provider_ref
        else:
            if has_indices and not all(type(index) is int and index >= 0 for index in (choice_index, tool_index)):
                self.conv.owner._note(
                    "choice_unavailable",
                    "Supply nonnegative integer choice_index and tool_index from the response.",
                    misuse=True,
                )
                return _Choice(self.conv, name, arguments, None, self.scope,
                               turn=self._turn, provider_ref=provider_ref)
            matched = self._match_manual_choice(
                None, name, arguments,
                choice_index=choice_index, tool_index=tool_index, provider_ref=provider_ref,
            )
            if matched is not None:
                receipt = matched.receipt
                if provider_ref is None and matched.provider_ref is not None:
                    provider_ref = matched.provider_ref
            elif has_indices and self._done:
                self.conv.owner._note(
                    "choice_unavailable",
                    "Supply the actual choice_index and tool_index exposed by the response.",
                    misuse=True,
                )
                return _Choice(self.conv, name, arguments, None, self.scope,
                               turn=self._turn, provider_ref=provider_ref)
            else:
                payload = {"arguments": arguments}
                if raw is not None:
                    payload["raw"] = raw
                facts = {
                    "name": name,
                    "model_call_id": self.request.model_call_id if _accepted(self.request) else None,
                }
                if provider_ref is not None:
                    facts["provider_ref"] = provider_ref
                receipt = self.conv.owner._observe("model.tool_call", self.scope, payload, **facts)
                if not self._done:
                    self._pre_done_choices.append((receipt, name, arguments, provider_ref))
        return _Choice(self.conv, name, arguments, receipt, self.scope,
                       turn=self._turn, provider_ref=provider_ref)


class _Choice:
    """A host-selected tool choice with one attempt context per invocation."""

    def __init__(self, conv, name, arguments, receipt, scope, *, turn=MISSING, provider_ref=None):
        self.conv, self.name, self.arguments, self.receipt, self.scope = conv, name, arguments, receipt, scope
        self.turn = _TURN.get() if turn is MISSING else turn
        self._provider_ref = provider_ref
        self._count, self._only = 0, None
        self._disp_count = 0
        self._disp_receipt = None
        self._disp_scope = None

    def run(self, *, local=False):
        """Return an invocation context. Set ``local=True`` for local tools."""
        return _Attempt(self, local)

    def _disposition(self, action):
        conv, rec = self.conv, self.conv.owner._recorder
        if rec is None:
            self._disp_receipt = None
            self._disp_scope = None
            return None
        current = _TURN.get() is self.turn and self.turn is not None and not self.turn.closed
        if not current:
            self._disp_receipt = None
            self._disp_scope = None
            conv.owner._note(
                "attempt_context_unavailable",
                "Refuse or defer the choice in its originating live turn; late work remains unattributed.",
            )
            return None
        if not conv._valid() or self.scope is None:
            self._disp_receipt = None
            self._disp_scope = None
            return None
        self._disp_count = min(2, self._disp_count + 1)
        retention = conv.owner._retention(
            "host.dispatch",
            MISSING if self.arguments is MISSING else {"arguments": self.arguments},
            {"name": self.name, "action": action},
        )
        with rec.dispatch(
            action=action,
            name=self.name,
            arguments=self.arguments,
            decision_event_ids=[self.receipt.event_id] if _accepted(self.receipt) else [],
            complete=True,
            retention=retention,
        ) as entered:
            receipt = entered.receipt
            disp_scope = entered.scope
        if not _accepted(receipt):
            misuse = receipt.reason in ("invalid_input", "unavailable_boundary") or (
                receipt.reason == "invalid_scope" and not self.scope._disabled)
            conv.owner._note(
                "capture_unavailable",
                "Inspect recorder health and integration diagnostics; a rejected observation cannot identify a selected result.",
                misuse=misuse,
            )
        if self._disp_count == 1:
            self._disp_receipt = receipt
            self._disp_scope = disp_scope
        else:
            self._disp_receipt = None
            self._disp_scope = None
        return receipt

    def _bind_disposition_answer(self, message, *, prepared=False, key=MISSING):
        if not self.conv._valid() or self.conv.owner._recorder is None:
            return message
        if self._disp_count != 1 or self._count != 0:
            unknown = _Attempt(self, False)
            return self.conv._bind(unknown, message, prepared, key)
        attempt = _Attempt(self, True)
        attempt.scope = self._disp_scope
        attempt._count = 1
        if _accepted(self._disp_receipt) and self._disp_scope is not None:
            if isinstance(message, Mapping) and "content" in message:
                content = message["content"]
                paths = _text_paths(content)
                facts = {"sources": []}
                if paths is not None:
                    facts["text_paths"] = paths
                receipt = self.conv.owner._observe("host.tool_result", self._disp_scope, content, **facts)
                attempt._comparable = paths is not None
                attempt._single = receipt
        bind_prepared = False if attempt._comparable else prepared
        return self.conv._bind(attempt, message, bind_prepared, key)

    def _disposition_with_message(self, action, message, *, tool_call_id=None, prepared=False, key=MISSING):
        if tool_call_id is not None and (type(tool_call_id) is not str or not tool_call_id):
            raise ValueError("tool_call_id must be a nonempty string or None")
        if message is MISSING:
            return self._disposition(action)
        set_tc_id = False
        if type(message) is str:
            resolved_id = self._provider_ref if tool_call_id is None else tool_call_id
            formatted = {"role": "tool"}
            if type(resolved_id) is str and resolved_id:
                formatted["tool_call_id"] = resolved_id
            formatted["content"] = message
            message = formatted
        elif isinstance(message, Mapping):
            if tool_call_id is not None:
                existing_id = message.get("tool_call_id")
                if existing_id not in (None, tool_call_id):
                    raise ValueError("tool_call_id conflicts with message tool_call_id")
                if existing_id is None:
                    if not isinstance(message, MutableMapping):
                        raise ValueError("cannot set tool_call_id on an immutable mapping")
                    set_tc_id = True
        else:
            raise ValueError("message must be a string or mapping")
        conv, rec = self.conv, self.conv.owner._recorder
        if rec is None:
            if set_tc_id:
                message["tool_call_id"] = tool_call_id
            return message
        current = _TURN.get() is self.turn and self.turn is not None and not self.turn.closed
        if not current:
            if set_tc_id:
                message["tool_call_id"] = tool_call_id
            conv.owner._note(
                "attempt_context_unavailable",
                "Refuse or defer the choice in its originating live turn; late work remains unattributed.",
            )
            return message
        if not conv._valid() or self.scope is None:
            if set_tc_id:
                message["tool_call_id"] = tool_call_id
            return message
        if conv.owner.strict and (self._count > 0 or self._disp_count > 0):
            unknown = _Attempt(self, False)
            return conv._bind(unknown, message, prepared, key)
        if set_tc_id:
            message["tool_call_id"] = tool_call_id
        self._disposition(action)
        return self._bind_disposition_answer(message, prepared=prepared, key=key)

    def refuse(self, message=MISSING, *, tool_call_id=None, prepared=False, key=MISSING):
        """Record an explicit refusal, optionally formatting and binding a tool reply message."""
        return self._disposition_with_message(
            "refuse", message, tool_call_id=tool_call_id, prepared=prepared, key=key,
        )

    def defer(self, message=MISSING, *, tool_call_id=None, prepared=False, key=MISSING):
        """Record an explicit deferral, optionally formatting and binding a tool reply message."""
        return self._disposition_with_message(
            "defer", message, tool_call_id=tool_call_id, prepared=prepared, key=key,
        )

    def _invoked(self, attempt):
        self._count = min(2, self._count + 1)
        self._only = attempt if self._count == 1 else None

    def answer(self, message, *, prepared=False, key=MISSING):
        """Bind the message to the one unambiguous invocation or refusal/deferral and return it unchanged."""
        if self._count == 1 and self._disp_count == 0 and self._only is not None:
            return self._only.answer(message, prepared=prepared, key=key)
        if self._disp_count == 1 and self._count == 0:
            return self._bind_disposition_answer(message, prepared=prepared, key=key)
        unknown = _Attempt(self, False)
        return self.conv._bind(unknown, message, prepared, key)

    def answer_mcp(self, result, *, tool_call_id=None, transform=None, key=MISSING):
        """Format a text-only MCP tool result into an OpenAI tool message and bind it."""
        resolved_id = self._provider_ref if tool_call_id is None else tool_call_id
        message = _format_mcp_answer(result, tool_call_id=resolved_id, transform=transform)
        return self.answer(message, prepared=transform is not None, key=key)


class _Attempt:
    """Synchronous context for one tool invocation and its answer binding."""

    def __init__(self, choice, local):
        self.choice, self.local, self.scope = choice, local, choice.scope
        self._count, self._single, self._comparable = 0, None, False
        self._token = self._context = None
        self._active = False

    def __enter__(self):
        self._active = True
        self._token = _ACTIVE.set(self)
        conv, rec = self.choice.conv, self.choice.conv.owner._recorder
        current = _TURN.get() is self.choice.turn and self.choice.turn is not None and not self.choice.turn.closed
        if not current:
            self.scope = None
            conv.owner._note("attempt_context_unavailable", "Execute the choice in its originating live turn; late work remains unattributed.")
        if current and conv._valid() and rec is not None and self.scope is not None:
            action = "local" if self.local else "execute"
            retention = conv.owner._retention(
                "host.dispatch",
                MISSING if self.choice.arguments is MISSING else {"arguments": self.choice.arguments},
                {"name": self.choice.name, "action": action},
            )
            self._context = rec.dispatch(
                action=action, name=self.choice.name,
                arguments=self.choice.arguments,
                decision_event_ids=[self.choice.receipt.event_id] if _accepted(self.choice.receipt) else [],
                retention=retention,
            )
            self._context.__enter__()
            self.scope = rec.capture_scope()
        return self

    def __exit__(self, *exc):
        self._active = False
        _cleanup(self._context, _ACTIVE, self._token, self.choice.conv.owner, exc)
        return False

    def _invoked(self):
        self._count = min(2, self._count + 1)
        self._single = None
        self._comparable = False
        self.choice._invoked(self)

    def _finished(self, receipt):
        if self._count == 1:
            self._single = receipt

    def call(self, function, *args, **kwargs):
        """Invoke one explicitly local synchronous function without changing its value/error."""
        if not self.local or not self._active:
            self.choice.conv.owner._note("local_attempt_required", "Use choice.run(local=True) around call/acall.", misuse=True)
            self._invoked()
            return function(*args, **kwargs)
        self._invoked()
        result = function(*args, **kwargs)
        self._local_result(result)
        return result

    async def acall(self, function, *args, **kwargs):
        """Await one local async function and return its native result."""
        if not self.local or not self._active:
            self.choice.conv.owner._note("local_attempt_required", "Use choice.run(local=True) around call/acall.", misuse=True)
            self._invoked()
            return await function(*args, **kwargs)
        self._invoked()
        result = await function(*args, **kwargs)
        self._local_result(result)
        return result

    def _local_result(self, result):
        paths = _text_paths(result)
        payload = result if paths is not None else _normalize_local_payload(result)
        facts = {"sources": []}
        if paths is not None:
            facts["text_paths"] = paths
        receipt = self.choice.conv.owner._observe("host.tool_result", self.scope, payload, **facts)
        if self._count == 1:
            self._comparable = paths is not None
        self._finished(receipt)

    def answer(self, message, *, prepared=False, key=MISSING):
        """Bind the host's tool message to this invocation and return the same message."""
        return self.choice.conv._bind(self, message, prepared, key)

    def answer_mcp(self, result, *, tool_call_id=None, transform=None, key=MISSING):
        """Format a text-only MCP tool result into an OpenAI tool message and bind it."""
        resolved_id = self.choice._provider_ref if tool_call_id is None else tool_call_id
        message = _format_mcp_answer(result, tool_call_id=resolved_id, transform=transform)
        return self.answer(message, prepared=transform is not None, key=key)


class _Scoped:
    """A fixed recorder scope for existing lazy SDK adapters."""
    def __init__(self, recorder, scope, *, on_terminal=None):
        self._recorder, self._scope = recorder, scope
        self._on_terminal = on_terminal

    def capture_scope(self):
        return self._scope

    def observe(self, kind, *args, **kwargs):
        receipt = None
        try:
            receipt = self._recorder.observe(kind, *args, **kwargs)
            return receipt
        finally:
            if kind == "model.response" and self._on_terminal is not None:
                self._on_terminal(receipt)

    def __getattr__(self, name):
        return getattr(self._recorder, name)


class _MCP:
    """Forward discovery and calls to a host-owned MCP client or session."""

    def __init__(self, owner, native, name, kind):
        self.owner, self.native, self.name, self.kind = owner, native, name, kind
        self._resolved = None

    def _resolve_wrap(self):
        resolved = self._resolved
        if resolved is None:
            from .integrations._mcp_capture import OperationEvidence
            if self.kind == "session":
                from .integrations.mcp_session import wrap_session as wrap
            elif self.kind == "session_legacy":
                from .integrations.mcp_session_legacy import wrap_session as wrap
            else:
                from .integrations.mcp_client import wrap_mcp as wrap
            resolved = (OperationEvidence, wrap)
            self._resolved = resolved
        return resolved

    def _call(self, method, args, kwargs):
        owner, attempt = self.owner, _ACTIVE.get()
        rec, generation = owner._recorder, owner._generation
        scope = rec.capture_scope() if rec is not None and owner._live() else None
        selected = attempt is not None and attempt.choice.conv.owner is owner and attempt._active
        async def execute():
            active = (selected and attempt._active and attempt.scope is not None
                      and attempt.choice.conv._valid() and generation == owner._generation)
            if method == "call_tool" and selected:
                attempt._invoked()
            if rec is None or not owner._live() or generation != owner._generation:
                return await getattr(self.native, method)(*args, **kwargs)
            evidence_type, wrap = self._resolve_wrap()
            evidence = evidence_type()
            observed_scope = attempt.scope if active else scope if method == "list_tools" else None
            observer = wrap(_Scoped(rec, observed_scope),
                            self.native, client_id=self.name, retention_policy=owner._retention_policy)
            options = dict(kwargs, evidence=evidence)
            if method == "call_tool":
                options["decision"] = attempt.choice.receipt if active and _accepted(attempt.choice.receipt) else None
            try:
                return await getattr(observer, method)(*args, **options)
            finally:
                if method == "call_tool" and selected:
                    attempt._finished(evidence.terminal if active else None)
                if evidence.losses or not _accepted(evidence.terminal):
                    owner._note("capture_unavailable", "Native work completed or raised independently; inspect health for capture loss.")
        return execute()

    def call_tool(self, *args, **kwargs):
        """Forward native tool arguments and return an awaitable native result."""
        return self._call("call_tool", args, kwargs)

    def list_tools(self, *args, **kwargs):
        """Forward native discovery options and return an awaitable native result."""
        return self._call("list_tools", args, kwargs)
