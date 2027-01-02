# Capture API

The core, SDK-free recording API (schema 6). Most LLM hosts should use [`AgentRecorder`](easy-integration.md), pure-Python workflows can use [`BehaviorRecorder`](agent-guide.md#record-typed-behavior-facts) for `host.operation`/`host.measurement`/`host.check` recording, and SDK adapters live in [Integrations](integrations.md).

```text
from evidattice import Recorder, RecorderError, MISSING

Recorder(path, *, capture, coverage, comparisons=True, environment=None, limits=None, mode="append")
rec.path -> Path
rec.run_id -> str                           # retained after close() for assert_evidence(rec)
rec.turn(prompt, *, conversation_id=None, conditions=None,
         dataset_item_id=None, repeat_index=None)
rec.dispatch(*, action, name, arguments, decision_event_ids=(), complete=True)
rec.capture_scope() -> CaptureScope
rec.observe(kind, *, scope, payload=MISSING, facts=None) -> CaptureResult
rec.start_operation(*, scope, client_id, method, arguments, server_key=None, name=None,
                    decision_id=None, dispatch_event_id=None, link_basis="none",
                    complete=True, retention=None) -> CaptureResult
rec.finish_operation(ticket, *, status, result=MISSING, resolution="unknown", input_rounds=None,
                     error=None, text_paths=None, complete=True, retention=None) -> CaptureResult
rec.health() -> Health
rec.close(timeout=5.0) -> CloseResult       # also: await rec.aclose(timeout=5.0)
rec.finalize(timeout=5.0) -> CloseResult
```

## Construction

- **Values.** Payloads are plain JSON values: string-key dicts, lists, strings, finite numbers, booleans, `None`. Other objects are rejected. `MISSING` means "not exposed"; JSON `null` is an observed value.
- **`capture`.** `"content"` retains bodies; `"metadata"` omits them while keeping structure.
- **`comparisons`.** `False` disables original-text comparisons without disabling recording.
- **`coverage`.** Declares which producer observes each boundary:

  ```json
  {"producers": {"model": "provider-observer", "host": "host-observer", "mcp": "client-observer"}, "model_complete": false}
  ```

  All three keys in `producers` are required (`null` marks a boundary unavailable; captures for it are rejected). `model_complete` defaults to `false` and cannot be `true` without a model producer.
- **`path`, `mode`, and `run_id`.** `path` accepts a local `.sqlite` file in an existing directory, or an existing directory / trailing-`/` directory path (resolved to `<dir>/evidattice.sqlite` and exposed on `rec.path`). `mode="append"` (default) appends to an existing verified schema 6 file; `mode="exclusive"` raises `FileExistsError` if the file or a sidecar exists; `mode="overwrite"` resets a verified recording in place. Foreign, 0-byte, corrupt, and symlink files are always refused untouched with `FileExistsError`. `rec.run_id` returns the created run ID and stays readable after `close()` for `assert_evidence(rec)`. Configuration errors raise `ValueError`; storage errors raise `RecorderError`.
- **Processes.** Create one recorder per worker process on its own path. A recorder inherited across `fork` refuses every call with `wrong_process`.

### Typed metadata

`Recorder.observe` provides `TypedDict` overloads for all 8 observation kinds — including `host.operation` (`name`), `host.measurement` (`name`), and `host.check` (`name`, `state`) — validated statically by `mypy` and enforced at runtime.

```python
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, TypedDict

from evidattice import Recorder


class Producers(TypedDict):
    model: str | None
    host: str | None
    mcp: str | None


class Coverage(TypedDict):
    producers: Producers


class CacheFacts(TypedDict):
    owner: Literal["host"]


coverage: Coverage = {"producers": {"model": None, "host": "app-cache", "mcp": None}}
facts: CacheFacts = {"owner": "host"}

with TemporaryDirectory() as directory:
    recorder = Recorder(Path(directory) / "cache.sqlite", capture="metadata", coverage=coverage)
    try:
        receipt = recorder.observe("cache.served", scope=recorder.capture_scope(), facts=facts)
        if receipt.status != "accepted":
            raise RuntimeError(receipt.reason)
    finally:
        closed = recorder.close()
    if not closed.portable:
        raise RuntimeError(closed.reason)
    print(receipt.status, closed.portable)
```

Invalid constructor inputs raise `ValueError` before creating the database; invalid observation or operation facts return a `rejected` receipt with `reason="invalid_input"`. See [Receipts](#receipts).

## Limits

`limits` overrides these defaults (unknown keys or non-positive / non-integer values raise `ValueError`):

| Key | Default | Unit |
|---|---:|---|
| `ordinary_items` | 256 | Queued ordinary bundles |
| `ordinary_bytes` | 8,388,608 | Queued ordinary bytes |
| `completion_items` | 64 | Reserved operation completions |
| `completion_bytes` | 262,144 | Reserved completion bytes |
| `batch_items` | 64 | Bundles per writer batch |
| `batch_bytes` | 1,048,576 | Bytes per writer batch |
| `batch_delay_ms` | 20 | Milliseconds |
| `committed_cache_items` | 512 | Cached committed identities |
| `busy_timeout_ms` | 1,000 | SQLite busy wait, milliseconds |

Fixed bounds: comparison projection 1 MiB; IDs/names/labels 256 bytes; JSON Pointers 1,024 bytes; error origin/type 64 bytes; signed 64-bit integers.

## Receipts

Every capture call returns a `CaptureResult`: `status` (`accepted`, `rejected`, `closed`), `reason`, `event_id`, `turn_id`, `model_call_id`, `decision_id`, `operation_id`, `ticket`, `losses`.

- **Accepted means queued, not committed.** Check `close()` for durable portability.
- Capture failures never replace host return values, exceptions, or cancellation.
- Reasons: `invalid_input`, `invalid_scope`, `unavailable_boundary`, `capacity`, `duplicate_completion`, `prerequisite_lost`, `writer_failed`, `closed`, `wrong_process`.
- A model tool decision has two IDs: `decision_id` (used by MCP operations) and `event_id` (used by answer bindings and dispatch sources).

## Scopes

- `rec.turn(...)` and `rec.dispatch(...)` are synchronous context managers safe inside async tasks, yielding `.receipt`, `.scope`, and (on exit) `.exit_receipt`.
- `rec.capture_scope()` returns the current immutable `CaptureScope` (`run_id`, `turn_id`, `dispatch_event_id`). Capture it at call entry and pass it explicitly to `observe` / `start_operation` (including delayed stream callbacks).
- A rejected turn yields a disabled scope whose captures return `invalid_scope` without leaking into an outer turn.
- Turn exit records `host_outcome` (`returned`, `error`, `cancelled`). `capture_state` becomes `complete` or `partial` on clean close.
- `dataset_item_id` accepts `str` up to 256 UTF-8 bytes (or `None`); `repeat_index` accepts non-boolean `int` in `0..2**63 - 1` (or `None`). Invalid values return `invalid_input` on turn entry and write no turn row.

## Turn conditions and run environment

Pass per-turn experimental or routing inputs (for example fixture version or prompt variant) in `turn(..., conditions=...)`. Evidattice hashes sorted compact JSON of `conditions` into `turns.condition_key` (SHA-256) so matching turns group cleanly across runs, while `Recorder(..., environment=...)` records run-wide metadata (such as commit SHA, build tag, or suite label) in `runs.environment_json` and displays bounded tags in `evidattice runs --text`.

```python
from evidattice import Recorder, inspect

rec = Recorder(
    "recordings/",
    capture="metadata",
    environment={"build": "0.6.0", "suite": "eval"},
    coverage={"producers": {"host": "eval-runner", "model": None, "mcp": None}},
)
try:
    with rec.turn("Summarize", conditions={"fixture": "v1", "variant": "brief"}) as turn:
        assert turn.receipt.status == "accepted"
finally:
    closed = rec.close()
assert closed.portable

rows = inspect.query(rec.path, "SELECT run_id, turn_id, condition_key FROM turns WHERE run_id = ?", [rec.run_id])
assert rows["ok"] and len(rows["data"]["rows"]) == 1
```

## Observations

`observe(kind, ...)` accepts exactly these eight kinds. Common optional facts: `complete=True`, `retention=None`, `instance_id=None`.

| Kind | Boundary | Payload | Specific facts |
|---|---|---|---|
| `model.request` | `model` | Submitted request JSON | `message_path="/messages"`, `messages=None`, `field_paths=[]`, `catalog_path=None`, `insertions=[]` |
| `model.tool_call` | `model` | `{"arguments": ..., "arguments_raw": ...}` (either optional) | `name` (required, nullable), `model_call_id=None`, `provider_ref=None` |
| `model.response` | `model` | Consumed response JSON | `model_call_id=None`, `state="complete"` (`complete`, `partial`, `error`, `cancelled`), `usage=None` |
| `host.tool_result` | `host` | Host-prepared or local tool result | `sources=[]`, `text_paths=None` |
| `host.operation` | `host` | Optional JSON payload or `MISSING` | `name` (required), `state="ok"` (`ok`, `error`, `timeout`, `cancelled`, `skip`), `duration_ms=None`, `error_type=None`, `rerun=False` |
| `host.measurement` | `host` | Observed JSON value (or canonical decimal string) or `MISSING` | `name` (required), `state="present"` (`present`, `missing`, `redacted`, `censored`), `unit=None`, `value_type=None`, `reason=None` |
| `host.check` | `host` | Optional JSON payload or `MISSING` | `name` (required), `state` (required: `pass`, `fail`, `unknown`, `not_applicable`, `skip`), `reason=None` |
| `cache.served` | `host` or `mcp` | Served content or `MISSING` | `owner` (required: `host` or `client`), `operation_id`, `client_id`, `cache_id`, `cache_scope`, `ttl_ms` |

**Request annotations.** `messages` is `None` (binding context unavailable) or one item per message:

```text
{"bindings": [{"decision_event_id", "pointer", "result_event_id": None, "text_paths": None}] or None,
 "unresolved": [{"pointer", "reason", "provider_ref"}], "complete": True}
```

- `bindings: []` declares no tool answer; `None` marks binding unknown.
- `text_paths` are relative to the bound block (`[""]` selects a string itself, `[]` means zero text blocks, `None` means unavailable).
- `sources` items are `{"event_id", "slot": "payload", "pointer": ""}`; `insertions` items are `{"source_event_id", "target_pointer", "content"}` (writing `inserted_into` only when `content` matches the target).
- `usage` on `model.response` records `prompt_tokens`, `cached_tokens`, and `cache_write_tokens` (non-negative integers or `null`) regardless of body retention.

## Dispatch and MCP operations

- `dispatch(action=...)`: `execute`, `refuse`, `local`, or `defer`. Writes `host.dispatch` linked via `dispatch_source` to `decision_event_ids`. (`refuse` and `defer` satisfy `decision_accountability` in `gate` without requiring a follow-up tool answer.)
- `start_operation` writes `mcp.request`, creates an operation row, and returns a `ticket`. `link_basis`: `host_hook` (from dispatch), `propagated` (explicit `decision_id`), or `none` (unattributed).
- `finish_operation(ticket, status=...)` writes `mcp.response`. `status`: `ok`, `tool_error`, `protocol_error`, `transport_error`, `timeout`, `cancelled`, `local_error`. `resolution`: `remote`, `client_cache`, `host_cache`, `local`, `mixed`, `unknown`. Completion capacity is reserved at start; duplicate finishes are rejected; unfinished operations become `incomplete` at close.

## Retention

- `retention=None` follows `capture`. Overrides take `{"policy_id", "retained", "redacted": False, "truncated": False}` or `{"policy_id", "omitted_reason"}`; `capture="metadata"` always omits bodies.
- Comparison digests use original values with a per-run random HMAC key regardless of retention. Policy omission is not capture loss; capacity omission marks the turn `partial`.

## Health and close

`rec.health()` exposes `state` (`accepting`, `stopped`, `failed`, `wrong_process`), `dropped_events`, `writer_errors`, `reason_counts`, `open_operations`, and `ordinary` / `completion` capacities (`used_bytes`, `max_bytes`, `used_slots`, `max_slots`).

`close()` stops admission, drains the queue, marks unfinished work incomplete, and attempts a portable checkpoint. `CloseResult` fields: `writer_stopped`, `run_close_state` (`clean`, `incomplete`, `open`, or `None`), `portable`, and `reason` (`None`, `timeout`, `writer_running`, `busy`, `storage_error`, `unexpected_mode`, `invalid_checkpoint`, `wrong_process`).

- Portable does not guarantee complete. On timeout, call `close()` again or `finalize()` once the writer stops. `aclose()` avoids blocking the event loop.
- Avoid holding external write locks longer than `busy_timeout_ms`; read via [Inspection](inspection.md) or `snapshot`.

## Logging

Standard `logging` under `evidattice` (`NullHandler` only). Log messages contain fixed categories, run IDs, booleans, and counts — never prompts, bodies, names, paths, SQL, or exception text.

| Logger | Events |
|---|---|
| `evidattice._recorder` | INFO start/portable close; WARNING capture rejection, capacity loss, incomplete close; ERROR capture/finalization failure |
| `evidattice._storage` | ERROR writer transaction, drain, or close failure |
| `evidattice.integrations._common` | WARNING first evidence loss per kind in an adapter call |
| `evidattice.easy` | WARNING first integration note per reason when recording is enabled |
| `evidattice._inspect_common` | WARNING schema/storage/WAL/deadline failures; DEBUG completed reads |
| `evidattice._snapshot` | INFO verified snapshot; WARNING failure; ERROR cleanup failure |
