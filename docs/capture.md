# Capture API

The core, SDK-free recording API (schema 6). Most hosts should use [`AgentRecorder`](easy-integration.md); SDK adapters are in [Integrations](integrations.md).

```text
from evidattice import Recorder, RecorderError, MISSING

Recorder(path, *, capture, coverage, comparisons=True, environment=None, limits=None, mode="append")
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
rec.close(timeout=5.0) -> CloseResult        # also: await rec.aclose(timeout=5.0)
rec.finalize(timeout=5.0) -> CloseResult
```

## Construction

- **Values.** Payloads are plain JSON values: string-key dicts, lists, strings, finite numbers, booleans, `None`. Other objects are rejected. `MISSING` means "not exposed"; JSON `null` is an observed value.
- **`capture`.** `"content"` retains bodies; `"metadata"` omits them and keeps structure.
- **`comparisons`.** `False` disables original-text comparisons, not recording.
- **`coverage`.** Which component observes each boundary:

  ```json
  {"producers": {"model": "provider-observer", "host": "host-observer", "mcp": "client-observer"}, "model_complete": false}
  ```

  All three keys in `producers` are required. `null` declares a boundary unavailable; captures for it are rejected. `model_complete` defaults to `false` and cannot be `true` without a model producer.
- **`path` and `mode`.** A local `.sqlite` file in an existing directory. `mode="append"` (default) appends to an existing verified Evidattice schema 6 database; `mode="exclusive"` raises `FileExistsError` if the file or a sidecar exists; `mode="overwrite"` resets a verified Evidattice database in place. Non-Evidattice, 0-byte, corrupt, or symlink files are always refused untouched with `FileExistsError`. Configuration errors raise `ValueError`; storage failure raises `RecorderError`.
- **Processes.** One recorder per process, each with its own path, created inside the worker. A recorder inherited through fork refuses every call with `wrong_process`.

### Typed metadata

Pass application-defined `TypedDict` records directly. This example leaves `model_complete` at its default and declares only `owner` for the cache observation.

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

Mypy can accept a record with a wrongly typed optional field when the required fields match. The recorder validates supplied values at runtime. Invalid configuration, including malformed `coverage`, raises `ValueError` before creating the database. Check `status` and `reason` on each capture receipt. An observation or operation with malformed metadata returns `rejected` with reason `invalid_input`. [Capture receipts](#receipts)

## Limits

`limits` overrides these defaults. Unknown keys and non-positive or non-integer values are configuration errors.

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

Fixed: comparison projection 1 MiB; IDs, names and labels 256 bytes; JSON Pointers 1,024 bytes; error origin and type 64 bytes; integers must fit signed 64-bit.

## Receipts

Every capture call returns a `CaptureResult`: `status` (`accepted`, `rejected`, `closed`), `reason`, `event_id`, `turn_id`, `model_call_id`, `decision_id`, `operation_id`, `ticket`, `losses`.

- **Accepted means queued, not committed.** `close()` reports what reached storage.
- Capture failures come back as receipts. They never replace the host's result, exception or cancellation.
- Reasons: `invalid_input`, `invalid_scope`, `unavailable_boundary`, `capacity`, `duplicate_completion`, `prerequisite_lost`, `writer_failed`, `closed`, `wrong_process`.
- A decision has two identifiers: `decision_id` is used by operations; its `event_id` is used by answer bindings and dispatch sources.

## Scopes

- `rec.turn(...)` and `rec.dispatch(...)` are synchronous context managers, usable inside async tasks. The yielded value has `.receipt`, `.scope` and, after exit, `.exit_receipt`.
- `rec.capture_scope()` returns the current immutable scope (`run_id`, `turn_id`, `dispatch_event_id`). `observe` and `start_operation` need an explicit `scope`; `None` is invalid.
- Take the scope when a call is invoked and keep it for later callbacks, such as stream consumption.
- A rejected turn yields a disabled scope: captures in it return `invalid_scope` and are not attributed to an outer turn.
- Turn exit records `host_outcome`: `returned`, `error` or `cancelled`. `capture_state` stays `unknown` until an orderly close, then becomes `complete` (turn ended, no loss, nothing unfinished) or `partial`.
- `conditions` are stored with the turn; `condition_key` is the SHA-256 of their sorted compact JSON.

`dataset_item_id` accepts a built-in string of up to 256 UTF-8 bytes, including the empty string. `repeat_index` accepts a built-in integer from `0` through `2**63 - 1`. Boolean values are invalid. For either field, omission and explicit `None` are stored as SQLite `NULL`. Invalid inputs return an `invalid_input` receipt on turn entry and create no turn row.

## Build metadata and logical attempts

Pass comparable inputs, such as a fixture version and a feature variant, in `turn(..., conditions=...)`. Put declared build identity, commit SHA, branch, parent, sequence, and date in the recorder's `environment` under a host-defined `build` key. The condition key hashes only `conditions`. For a known date, record its kind (for example, `build_utc` or `release_utc`) and its UTC value. Leave the date absent or use `{"type": "unknown", "value": null}` when the date is missing, conflicting, or ambiguous. Use only supplied date evidence.

Put the host-issued attempt token under `environment["companion"]` when a recorder run belongs to one logical attempt. Give the token a project, suite, suite run, logical execution, attempt, authorized source slots, and lifetime. The host issues a fresh attempt ID on retry. In this convention the token is valid for the named attempt from its start through its end, and only for its listed slots. Associate each participating slot with its actual recorder-issued `run_id` and `turn_id` from an accepted turn. The token is declared metadata. Use a verified mapping for each cross-source association, even when labels match.

With Evidattice installed in the active Python environment, run this SDK-free example. It creates temporary recordings and reads back the observed IDs, dates, and condition keys.

```sh
python -I -B - <<'PY'
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from evidattice import Recorder, inspect


def record(root, attempt, build, variants):
    path = root / f"{attempt}.sqlite"
    token = {"project": "demo", "suite": "response-format", "suite_run": "local-sweep",
             "logical_execution": "sample-17", "attempt": attempt,
             "source_slots": ["host-recorder"], "lifetime": "one attempt"}
    environment = {"build": build, "companion": token}
    recorder = Recorder(path, capture="metadata", environment=environment,
                        coverage={"producers": {"host": "example", "model": None, "mcp": None}})
    observed = {}
    try:
        for variant in variants:
            with recorder.turn("Example input", conditions={"fixture": "sample-v1", "variant": variant}) as turn:
                assert turn.receipt.status == "accepted", turn.receipt.reason
                observed[turn.scope.turn_id] = (turn.scope.run_id, variant)
    finally:
        closed = recorder.close()
    assert closed.portable, closed.reason

    result = inspect.query(path, """
        SELECT run_id, turn_id, environment_json, condition_key
        FROM runs JOIN turns USING (run_id)
    """)
    assert result["ok"], result["error"]
    rows = result["data"]["rows"]
    assert {row[1] for row in rows} == observed.keys()
    keys = {}
    for run_id, turn_id, metadata, key in rows:
        captured_run, variant = observed[turn_id]
        retained = json.loads(metadata)
        assert run_id == captured_run and retained == environment
        date = retained["build"].get("date", {"type": "unknown", "value": None})
        print(token["attempt"], run_id, turn_id, variant, key, date)
        keys[variant] = key
    return keys


with TemporaryDirectory() as directory:
    root = Path(directory)
    a = record(root, "attempt-1",
               {"identity": "A", "date": {"type": "build_utc", "value": "2025-07-01T07:00:00Z"}},
               ["brief"])
    b = record(root, "attempt-2", {"identity": "B"}, ["brief", "detailed"])
    c = record(root, "attempt-3",
               {"identity": "C", "date": {"type": "unknown", "value": None,
                                          "local_time": "2025-11-02T01:30:00",
                                          "timezone": "America/New_York"}},
               ["brief"])
    assert a["brief"] == b["brief"] == c["brief"]
    assert b["brief"] != b["detailed"]
PY
```

The three `brief` turns share a condition key across builds. The `detailed` turn has a different key on build B. The printed dates show one declared UTC value and two unknowns. Each line carries its attempt label and the recorded run and turn IDs.

## Observations

`observe(kind, ...)` accepts only these kinds. Common optional facts: `complete=True`, `retention=None`, `instance_id=None`.

| Kind | Payload | Facts |
|---|---|---|
| `model.request` | The submitted JSON | `message_path="/messages"`, `messages=None`, `field_paths=[]`, `catalog_path=None`, `insertions=[]` |
| `model.tool_call` | `{"arguments": ..., "arguments_raw": ...}`, either may be absent | `name`, `model_call_id=None`, `provider_ref=None` |
| `model.response` | The consumed response | `model_call_id=None`, `state="complete"` (`complete`, `partial`, `error`, `cancelled`), `usage=None` |
| `host.tool_result` | The material the host prepared | `sources=[]`, `text_paths=None` |
| `cache.served` | The served content, or `MISSING` | `owner` (`host` or `client`), `operation_id`, `client_id`, `cache_id`, `cache_scope`, `ttl_ms` |

**Request annotations.** `messages` is `None` (binding context unavailable) or one item per message:

```text
{"bindings": [{"decision_event_id", "pointer", "result_event_id": None, "text_paths": None}] or None,
 "unresolved": [{"pointer", "reason", "provider_ref"}], "complete": True}
```

- `bindings: []` states that the message contains no tool answer; `None` states that this is unknown.
- `text_paths` are relative to the bound block; `[""]` selects a string block itself, `[]` means zero text blocks, `None` means unavailable.
- `sources` items are `{"event_id", "slot": "payload", "pointer": ""}`. `insertions` items are `{"source_event_id", "target_pointer", "content"}`; an `inserted_into` link is written only if `content` equals what is at the target.
- Nothing is resolved by name, argument, timing or equal text. Missing references stay unknown.

**Usage.** `usage` on `model.response` keeps exactly `prompt_tokens`, `cached_tokens` and `cache_write_tokens`; each is a non-negative integer or `null`. It is the provider's report, kept even when the body is omitted.

## Dispatch and MCP operations

- `dispatch(action=...)`: `execute`, `refuse`, `local` or `defer`. It writes a `host.dispatch` event linked to the given decision events.
- `start_operation` writes `mcp.request` and a running operation, and returns a `ticket`. `link_basis`:
  - `host_hook`: attribution comes from a dispatch, explicit or from the scope.
  - `propagated`: attribution comes from an explicit `decision_id`; no explicit dispatch.
  - `none`: no attribution; the ambient dispatch is ignored.
- `finish_operation(ticket, status=...)` writes `mcp.response`. `status`: `ok`, `tool_error`, `protocol_error`, `transport_error`, `timeout`, `cancelled`, `local_error`. `resolution`: `remote`, `client_cache`, `host_cache`, `local`, `mixed`, `unknown`. `error` is `None` or `{"origin", "type", "code"}`. `text_paths` selects the result's text for comparison.
- Completion capacity is reserved at start, so a finish is admitted even when the ordinary queue is full. A second finish for the same ticket is rejected. Operations still running at close become `incomplete`.

## Retention

- `retention=None` follows `capture`. An override is `{"policy_id", "retained", "redacted": False, "truncated": False}`, or `{"policy_id", "omitted_reason"}` to store no body. `capture="metadata"` always wins.
- Comparison digests are computed from the original values with a per-run random HMAC key, whatever is retained.
- Omission by policy is not capture loss. Omission because capacity ran out makes the turn `partial`.

## Health and close

`rec.health()`: `state` (`accepting`, `stopped`, `failed`, `wrong_process`), `dropped_events`, `writer_errors`, `reason_counts`, `open_operations`, and `ordinary` / `completion` with `used_bytes`, `max_bytes`, `used_slots`, `max_slots`.

`close()` stops admission, drains the queue, marks unfinished work incomplete and tries to make the file portable. `CloseResult`:

| Field | Values |
|---|---|
| `writer_stopped` | The writer thread was joined |
| `run_close_state` | `clean`, `incomplete`, `open`, or `None` if unknown |
| `portable` | The file was verified readable on its own, without WAL |
| `reason` | `None`, `timeout`, `writer_running`, `busy`, `storage_error`, `unexpected_mode`, `invalid_checkpoint`, `wrong_process` |

- Portable does not mean complete: an incomplete run can be portable.
- A timeout returns "not ready"; call `close()` again, or `finalize()` once the writer has stopped. Timeouts bound waiting, not operating-system I/O.
- `aclose()` does not block the event loop. Cancelling the wait does not cancel the shutdown.
- A lock held on the file for longer than `busy_timeout_ms` can fail the writer. Read with [inspection](inspection.md) or a snapshot, not with your own write connection.

## Logging

Standard `logging` under `evidattice`, with a `NullHandler` only.

| Logger | Events |
|---|---|
| `evidattice._recorder` | INFO start and clean portable close; WARNING capture rejection, capacity loss, incomplete close; ERROR unexpected capture or finalization failure |
| `evidattice._storage` | ERROR writer transaction, drain or close failure |
| `evidattice.integrations._common` | WARNING the first evidence loss of each kind in an adapter call |
| `evidattice.easy` | WARNING the first integration note of each reason, when the recorder has a destination |
| `evidattice._inspect_common` | WARNING schema, storage, WAL or deadline failures; DEBUG completed reads |
| `evidattice._snapshot` | INFO verified snapshot; WARNING failure; ERROR cleanup failure |

- Each rejection reason is logged once per recorder. Health counters keep counting.
- Messages hold fixed categories, run IDs, booleans and counts only: no prompts, bodies, names, paths, SQL or exception text.
- Handler exceptions are contained. Handlers run on the emitting thread; use `QueueHandler` for slow destinations.
