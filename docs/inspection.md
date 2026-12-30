# Inspection

Read-only readers for Evidattice recordings with application ID 0 and schema version 6, as a Python module and as the `evidattice` CLI (formats `mfr.inspect/1` and `mfr.diagnose/1`). They report what was recorded and what is unknown. They do not score answers, repair recordings or infer links.

```sh
evidattice runs FILE --text                           # list runs and environment tags
evidattice gate FILE --text                           # the verdict
evidattice check FILE --text                          # integrity and coverage check
evidattice doctor FILE                                # recorded gaps as text
evidattice doctor FILE --json                         # diagnostics for automation
evidattice turns FILE --last --text                   # turns with their flags
evidattice explain FILE --last --text                 # one turn
evidattice explain FILE --last --model-call ID --text # one model call
```

## Python

Import the readers with `from evidattice import inspect`. These signatures are for reference only. The [gate example](#gate) shows a complete call.

```text
inspect.runs(path, *, limit=50, cursor=None, max_output_bytes=65536, no_content=False, timeout=10.0)
inspect.find_turns(path, run_id=None, *, filters=None, limit=50, cursor=None, max_output_bytes=65536,
                   no_content=False, timeout=10.0, last=False)
inspect.explain(path, run_id=None, turn_id=None, model_call_id=None, *, max_output_bytes=65536,
                no_content=False, timeout=10.0)
inspect.slice(path, run_id=None, request_event_id=None, *, limit=1000, max_depth=12, max_output_bytes=65536,
              no_content=False, timeout=10.0)
inspect.payload(path, run_id=None, artifact_id=None, offset=0, max_bytes=4096, *, max_output_bytes=65536,
                no_content=False, timeout=10.0)
inspect.query(path, sql, params=None, *, limit=200, timeout=10.0, max_output_bytes=65536, no_content=False)
inspect.check(path, run_id=None, expect=None, *, max_output_bytes=65536, no_content=False, timeout=10.0)
inspect.gate(path, run_id=None, *, expect=None, min_activity=None, answers='all', max_output_bytes=65536, timeout=10.0)
inspect.diagnose(path, run_id=None, *, turn_id=None, limit=50, max_output_bytes=65536, no_content=True, timeout=10.0)
inspect.snapshot(path, output, *, timeout=10.0, overwrite=False)
inspect.schema()
```

Every function returns a plain dict, including for expected errors. `path` is a local file. Omitting `run_id` selects the latest recorded run (returning `invalid_request` / `no_runs` when the recording has no runs). Omitting `turn_id` in `inspect.explain` selects the latest recorded turn in that run. `inspect.payload` and `inspect.slice` still require `artifact_id` and `request_event_id`, returning `invalid_request` when omitted. Invalid argument values return `invalid_request`. For `inspect.gate`, omitting `expect` and `min_activity` infers the boundary profile and default minimum activity from the recording's producers (`model+host[+mcp]`: `{"answer_occurrences": 1}`; `mcp`-only proxy: `{"tool_calls": 1}`; `host`-only behavior/pytest: `{"turns": 1}`).

## Limits

| Limit | Default (range) |
|---|---|
| Encoded JSON result | 65,536 bytes (1,024 to 1,048,576) |
| Timeout per read | 10 s (up to 30) |
| `runs`, `find_turns` items | 50 (1 to 200) |
| `explain` | 50 calls; 200 detail records |
| `slice` records / depth | 1,000 / 12 (1 to 1,000 / 0 to 12) |
| `payload` bytes | 4,096 (4 to 65,536) |
| `query` rows / SQL text | 200 (1 to 1,000) / 65,536 bytes |
| `query` value or row | 8,388,608 bytes |
| `check` witnesses | 10 per item |
| `diagnose` events | 50 (1 to 200) |
| Display string | 512 bytes |
| Cursor | 8,192 characters |
| Diagnostics | 20 `unknowns`, 20 `cutoffs`; the rest are counted |

The timeout applies per read. Directory selection, looking up a run or the last turn, and rendering model call details can each require additional reads. Each has its own deadline.

## Result envelope

```json
{"format": "mfr.inspect/1", "operation": "explain", "ok": true,
 "scope": {"run_id": "r_...", "turn_id": "t_..."}, "data": {},
 "unknowns": [], "cutoffs": [], "diagnostics_omitted": {"unknowns": 0, "cutoffs": 0},
 "error": null, "untrusted_content": true}
```

- `ok` says the read completed. A completed `check` or `gate` with failures still has `ok: true`.
- On error: `ok: false`, `data: null`, `error: {"code", "reason", "message"}`.
- `unknowns` and `cutoffs` entries have `code`, `path`, `ids`, `count`. A non-empty list, a non-zero `diagnostics_omitted` or `has_more: true` means the view is incomplete.
- IDs and cursors are never clipped. If the required part of a result cannot fit, the error is `limit_exceeded`.

| Error code | Exit | Meaning |
|---|---:|---|
| `invalid_request` | 1 | Bad arguments, refused destination, no recorded runs (`no_runs`) |
| `unknown_run`, `unknown_turn`, `unknown_event`, `unknown_artifact` | 1 | ID not in the selected scope |
| `cursor_mismatch` | 1 | Invalid cursor, or its query changed |
| `payload_omitted` | 1 | The artifact has no retained body |
| `content_disabled` | 1 | `payload` or `query` under `no_content` |
| `sql_rejected` | 1 | Statement, function, binding or result type not allowed |
| `query_timeout` | 1 | The deadline expired |
| `limit_exceeded` | 1 | The result cannot fit its cap |
| `incompatible_schema` | 3 | Unsupported application ID or schema version, or invalid recording schema |
| `recording_unreadable` | 3 | Missing, unreadable or corrupt file |
| `recording_open_wal` | 3 | The recording is still open and could not be read |

Exit 0 is success. `check` and `gate` exit 2 on a failed requirement, otherwise 4 on an unknown one; fail outranks unknown. Interrupt is 130.

## Records

| Record | Fields |
|---|---|
| Run | `run_id, started_at, ended_at, close_state, dropped_events, writer_errors, coverage, health` |
| Turn | `run_id, turn_id, conversation_id, started_at, ended_at, prompt_ref, dataset_item_id, repeat_index, condition_key, conditions, host_outcome, capture_state, coverage` |
| Event | Columns of `events` without `details_json`, plus `authoritative`, `complete` |
| Operation | Columns of `operations` |
| Artifact | Columns of `artifacts` without `body_text` |
| Link | Columns of `links` without `details_json`, plus `binding_format, message_artifact_id, relative_pointer, result_event_id` |
| Member | Columns of `request_members` |
| Answer | `run_id, request_event_id, turn_id, model_call_id, request_sequence, message_index, message_artifact_id, link_id, source_event_id, binding_witness_event_id, binding_request_event_id, target_pointer, association_state, result_event_id, text_equal, comparison_reason, origin, origin_reason, origin_status, dispatch_event_id` |

- `text_equal` compares the recorded result text (from MCP or a text-returning local `attempt.call` / `attempt.acall`) with the text submitted to the model. `forwarded_changed` compares the arguments the model chose with the arguments the host dispatched. Both use only explicit links, and are `null` when the comparison is unavailable.
- Answer `origin` is `mcp`, `local` or `unavailable`.
- `no_content=True` returns metadata only: `conditions` is `null`, and `payload` and `query` are refused. Metadata can still be sensitive.

## `runs` and `find_turns`

`data = {"items": [...], "next_cursor": str | null, "has_more": bool}`. Runs are ordered by `(started_at, run_id)`, turns by `(started_at, turn_id)`. A turn item is `{"turn", "counts", "flags"}`.

- `counts`: `events, observed_events, model_calls, model_requests, model_responses, decisions, operations, request_members, input_answers, produced_answers`.
- `flags` (true means a recorded witness exists):
  - `tool_error`: an operation ended in `tool_error`, `protocol_error`, `transport_error`, `timeout` or `local_error`.
  - `text_mismatch`: an answer submitted in this turn has `text_equal: false`.
  - `unattributed_operation`: a `tools/call` with `link_basis: none`.
  - `forwarded_change`: a host dispatch whose arguments differ from the model's.
- `filters`: `condition_key`, `host_outcome`, `capture_state` and the four flags, combined with AND.
- `last=True` returns the newest matching turn. A cursor is bound to its file, run, filters and content policy.

## `explain`

`data = {"turn", "counts", "flags", "calls", "unassigned_operations", "detail"}`. A call summary has `model_call_id, request_event_ids, response_event_ids, decision_event_ids, operation_ids, complete`.

With `model_call_id`, `detail` holds `events, operations, links, artifacts, members, input_answers, produced_answers, dispatches, totals`:

- `input_answers` are the tool answers this call's request submitted; `produced_answers` are the answers to this call's decisions, wherever they were submitted.
- `dispatches` rows are `{decision_event_id, dispatch_event_id, forwarded_changed, comparison_reason}`.
- `totals` has the exact size of each array before the 200-record cap.

## `diagnose` and `doctor`

`diagnose` returns `format: "mfr.diagnose/1"` with `data = {run, diagnostics, preparations, evaluated_events, event_limit, events_remaining, diagnostics_omitted, preparations_omitted, whole_run_verdict: "not_evaluated"}`. Each diagnostic has `code`, `location`, `observed` and `hint`.

- It lists capture gaps. It does not report text mismatches or tool errors, and it never gives a verdict: an empty list is not a pass.
- A preparation entry has `state` (`matches`, `differs`, `unknown`), `prepared_text_equal`, `raw_text_equal`, `reason`, `source_count`, `unavailable_sources`, `semantic_equivalence: "not_verified"`. A declared preparation never clears `text_mismatch`.

## `check`

Integrity and availability of one run. `data = {run, status, items, stats, required_failures, required_unknowns}`. Nine items, each with `id, required, status, unit, applicable, observed, unknown, failed, witnesses`:

| Item | Fails when | Unknown when |
|---|---|---|
| `coverage.model`, `coverage.host`, `coverage.mcp` | The boundary is in `expect` but has no producer | The declaration is missing or malformed |
| `capture_health` | Events were dropped or the writer failed | The run is open or unclean, or a turn is incomplete |
| `artifact_storage` | A retained body contradicts its length or hash | Metadata cannot be verified |
| `request_structure` | A stored request manifest is malformed | The manifest is missing, omitted or partial |
| `operation_lifecycle` | Start and end contradict each other | An operation never finished |
| `links` | A link has the wrong kind, order or shape | An endpoint was not observed |
| `answer_bindings` | A binding contradicts the record | A binding is unresolved or unavailable |

- `expect` is `None` or a subset of `model`, `host`, `mcp`. A boundary with no producer that is not expected is `not_applicable`.
- `stats`: `turns, events, observed_events, model_calls, model_requests, model_responses, decisions, artifacts, operations, links, findings, request_members, answer_occurrences, linked_answers, unresolved_answers, text_equal, text_mismatch, text_unknown, forwarded_changed, forwarded_equal, forwarded_unknown`.
- `check` does not judge answers. A text mismatch only appears in `stats.text_mismatch`.

## `gate`

The verdict for one complete run. `data.status` is `pass`, `fail` or `unknown`. In the [demo directory](#cli), this Python example prints `pass`.

```python
from evidattice import inspect

result = inspect.gate(
    "evidattice-demo.sqlite",
    expect=["model", "host", "mcp"],
    min_activity={"turns": 1, "model_requests": 2, "model_responses": 2,
                  "decisions": 1, "tool_calls": 1, "answer_occurrences": 1},
)
print(result["data"]["status"] if result["ok"] else result["error"])
```

- The CLI, MCP `gate` tool, Python `inspect.gate` and `assert_evidence` all infer `expect` and `min_activity` from the recording's producers when omitted: `model+host[+mcp]` requires `{"answer_occurrences": 1}`, `mcp`-only proxy requires `{"tool_calls": 1}`, and `host`-only (`BehaviorRecorder` / pytest) requires `{"turns": 1}` (evaluating turn outcomes, `host.operation` and `host.check` events). Read the applied policy in `data.expectations`.
- Custom `expect` accepts any valid boundary profile (`model+host+mcp`, `model+host`, `mcp` or `host`). Custom `min_activity` replaces the default and must require at least one positive count; policies that include `model` require at least one positive count beyond `turns` (for example `--min-turns 1 --min-answer-occurrences 1`).
- Set the policy with `--expect`, `--min-turns`, `--min-model-requests`, `--min-model-responses`, `--min-decisions`, `--min-tool-calls` and `--min-answer-occurrences`.
- Passing requires the expected coverage, clean capture health, complete turns, and for every submitted answer a valid link to its decision and result, with matching text or a fully validated declared preparation. Every `tools/call` must be attributed to a model decision or a declared host operation (when model/host coverage is in scope).
- A tool error that was recorded completely is not a failure.
- Local text tool answers produced via `AgentRecorder`'s `attempt.call(...)` or `attempt.acall(...)` compare their text directly; non-comparable local dispatches stay unknown unless `answers="mcp"` (`--answers mcp`) is set. `answers="mcp"` excludes the text comparison of validated local answers only, requires at least one MCP answer, and reports excluded answers in `excluded_count`.
- The whole run is evaluated in one transaction, beyond any page or sample limit. A timeout is an error, never a partial pass.
- `gate --text` prints `VERDICT:`, the scope, `Expected:` and `Actual:` lines and the witnesses.
- The gate checks recorded evidence. It does not judge answer quality and cannot show that no unobserved call happened.

## `slice`

Everything behind one model request. `data = {root_request_event_id, runs, turns, events, operations, links, artifacts, members, answers, complete, frontier}`. It follows explicit links breadth-first; `complete: false` and `frontier` (`{kind, id, depth, reason}`) show where it stopped.

## `payload` and `query`

- `payload`: `data = {artifact, offset, returned_bytes, total_bytes, text, next_offset}`. Offsets are bytes of the retained UTF-8 text and must fall on a character boundary. Continue with `next_offset`.
- `query`: `data = {columns, rows, returned_rows, has_more}`. One `SELECT` or `WITH` statement; no `PRAGMA`, `EXPLAIN`, `VALUES` or writes. `params` is a list or a mapping of scalars. BLOB results are rejected; convert with `hex`.
- Allowed functions: `abs, avg, count, sum, total, min, max, round, coalesce, ifnull, nullif, length, lower, upper, substr, substring, trim, ltrim, rtrim, replace, instr, printf, format, typeof, hex, quote, unicode, char, like, glob, json, json_valid, json_extract, json_type, json_array_length, json_array, json_object, json_group_array, json_group_object, ->, ->>`.
- The tables are in `src/evidattice/schema.sql`; `observed_events` is the view of authoritative events.

## CLI

With the [base install](agent-guide.md#install) active, run this in a POSIX shell. The demo creates one portable schema 6 recording containing four tagged runs (with `faithful` latest).

```sh
parent=$(mktemp -d)
evidattice demo --output-dir "$parent"
DEMO="$parent/evidattice-demo.sqlite"
evidattice gate "$DEMO" --text
evidattice doctor "$DEMO"
evidattice doctor "$DEMO" --json
```

Expect `VERDICT: PASS`. The first `doctor` command prints diagnostics as text by default. For automation, `evidattice doctor FILE --json` emits one `mfr.diagnose/1` object. All six inspection commands (`runs`, `check`, `turns`, `explain`, `gate` and `doctor`) accept mutually-exclusive `--json` and `--text` flags (`doctor` defaults to text; the other five default to JSON).

### Files and directories

Every `DB` input in the table accepts a schema 6 file or a directory, including the **source** of `snapshot`. The CLI ranks direct regular `.sqlite` files by the newest modification time of the database or its WAL. An unreadable selection reports its error.

For automation, pass an explicit schema 6 file. Check the [closed pytest recording with SQLite](agent-guide.md#record-a-test-with-pytest).

With a directory, `evidattice runs "$parent"` prints the chosen path on stderr as `Selected recording: "/path/to/file.sqlite"`. Decode the JSON string after the prefix and reuse that path for subsequent reads. The Python readers and `evidattice mcp FILE` require an explicit file.

### Options by command

All `DB` commands take `--timeout` in seconds per read (default 10, greater than 0 and at most 30). Each extra read has its own deadline. When a command accepts `--run`, omitting it selects the latest recorded run; pass a run ID from `runs` to inspect an earlier run.

| Command | Output | Options besides `--timeout` |
|---|---|---|
| `runs DB` | JSON or `--text` | `--limit`, `--cursor`, `--json`, `--text`, `--max-output-bytes`, `--no-content` |
| `turns DB` | JSON or `--text` | `--run`, `--limit`, `--cursor`, `--json`, `--text`, `--last`, `--condition-key`, `--host-outcome`, `--capture-state`, `--tool-error`, `--text-mismatch`, `--unattributed-operation`, `--forwarded-change`, `--max-output-bytes`, `--no-content` |
| `explain DB` | JSON or `--text` | `--run`, required `--turn ID` or `--last`, `--model-call ID`, `--json`, `--text`, `--max-output-bytes`, `--no-content` |
| `doctor DB` | Text or `--json` | `--run`, `--turn ID` or `--last`, `--limit`, `--json`, `--text`, `--max-output-bytes`, `--no-content` |
| `check DB` | JSON or `--text` | `--run`, `--expect`, `--json`, `--text`, `--max-output-bytes`, `--no-content` |
| `gate DB` | JSON or `--text` | `--run`, `--expect`, `--answers`, `--json`, `--text`, `--min-turns`, `--min-model-requests`, `--min-model-responses`, `--min-decisions`, `--min-tool-calls`, `--min-answer-occurrences`, `--max-output-bytes` |
| `slice DB REQUEST_EVENT_ID` | JSON | `--run`, `--limit`, `--max-depth`, `--max-output-bytes`, `--no-content` |
| `payload DB ARTIFACT_ID` | JSON | `--run`, `--offset`, `--max-bytes`, `--max-output-bytes`, `--no-content` (refuses the read) |
| `sql DB SQL` | JSON | `--params JSON`, `--limit`, `--max-output-bytes`, `--no-content` (refuses the read) |
| `snapshot DB OUT` | JSON | `--overwrite` (atomically replace an existing closed Evidattice schema 6 file) |

- `runs --text` displays `demo_case` and bounded environment tags unless `--no-content` is passed. `check --text` renders the run header, check status, stats, items and bounded witnesses. Passing both `--json` and `--text` returns an `invalid_cli` JSON error with exit 1.
- `turns` takes `true` or `false` for the four issue flags. `--last` selects the latest turn by start time and excludes `--cursor`. On a recording with no turns, `turns --text` lists MCP operations.
- `schema` prints the complete fixed JSON contract without reading a recording, covering all 11 installed Python readers (including `diagnose`/`doctor`, `find_turns` `last`, `snapshot` `overwrite` and optional `run_id` defaults), limits (including `diagnose_events`), exit codes and auto-profile gate metadata. Use `evidattice COMMAND --help` for CLI options and MCP `tools/list` for tool arguments.
- `demo` writes four tagged runs into one portable file, prints text and accepts `--output` or `--output-dir`.
- [MCP inspection](mcp-inspection.md) accepts `--allow-content`. The [proxy](proxy.md) accepts `--record`, `--require-recording` and `--capture` before `--` and the child command. Both reserve stdout for protocol traffic. Proxy help goes to stderr.
- Reader usage errors return `invalid_request` / `invalid_cli` on stdout with exit 1. The proxy and demo use exit 2 for usage errors. Run `evidattice COMMAND --help` for examples and exits. `python -m evidattice` invokes the same CLI.

## Investigate a demo recording

Use `DEMO` and the `--run` IDs printed by `evidattice demo` from the [CLI example](#cli) or the [agent guide's failing verdict example](agent-guide.md#read-a-failing-verdict). The default gate requires model, host and MCP evidence and at least one submitted tool answer. FAIL takes precedence over UNKNOWN. Keep the gate flags, capture settings and preparation declarations fixed when investigating an unexpected result.

```sh
evidattice gate "$DEMO" --run "$FAITHFUL" --text   # exit 0
evidattice gate "$DEMO" --run "$INCOMPLETE" --text   # exit 4
```

On the same mutated run whose gate fails, both of these commands succeed.

```sh
evidattice check "$DEMO" --run "$MUTATED" --expect model,host,mcp   # exit 0
evidattice doctor "$DEMO" --run "$MUTATED"   # exit 0
```

`check` tests recording integrity and counts the mismatch in `data.stats.text_mismatch`. `doctor` lists recorded gaps. Here it prints the following line.

```text
No diagnostic items in this bounded view; this does not establish complete capture.
```

In the demo's `mixed` run, the synthetic local answer has no comparable result payload linked, so the default gate returns UNKNOWN. `--answers mcp` excludes validated local answers and requires at least one MCP answer. (Hosts using `AgentRecorder`'s `attempt.call`/`attempt.acall` with text results compare local answers directly and pass the default gate.)

```sh
evidattice gate "$DEMO" --run "$MIXED"   # exit 4
evidattice gate "$DEMO" --run "$MIXED" --answers mcp   # exit 0
```

Pass an explicit file (and `--run` for an earlier run) so subsequent reads inspect the same recording. The Python readers and `evidattice mcp` require a file.

```sh
evidattice runs "$DEMO"   # exit 0
evidattice turns "$DEMO" --run "$MUTATED" --last --text   # exit 0
evidattice explain "$DEMO" --run "$MUTATED" --last --text   # exit 0
evidattice explain "$DEMO"   # exit 1
evidattice runs "$demo_parent/missing.sqlite"   # exit 3
```

1. `runs FILE` lists run IDs in `data.items[].run_id`.
2. `gate FILE --run RUN` reports the verdict in `data.status`.
3. `turns FILE --run RUN` lists `data.items[].flags` and `data.items[].turn.turn_id`.
4. `explain FILE --run RUN --turn TURN` lists `data.calls[].model_call_id`. Supply `--turn` or `--last` to select a turn.
5. Add `--model-call CALL` to read `data.detail.input_answers[]` and the event payload references in `data.detail.events[]`.
6. `payload FILE ARTIFACT --run RUN` reads retained text from a recording made with content capture.

To read both sides of a mismatch, take `message_artifact_id` from the later call's input answer and `payload_ref` from the earlier call's `mcp.response` event. Use each ID in the payload command.

```text
evidattice explain FILE --run RUN --turn TURN --model-call CALL
evidattice payload FILE ARTIFACT --run RUN
```

Report the file, run, gate flags, verdict and exit code, event IDs, and any `unknowns` or `cutoffs`. Cite IDs from the output. Leave missing links unresolved.

## `snapshot`

`evidattice snapshot DB OUT` and `inspect.snapshot(path, output, *, timeout=10.0, overwrite=False)` copy a recording, including one that is still being written, into a portable file. `data = {output_path, journal_mode: "delete", verified: true, source_run_states: [{run_id, close_state}]}`.

- By default (`overwrite=False`), `OUT` must not exist and nothing is overwritten.
- With `--overwrite` (`overwrite=True`), an existing closed Evidattice schema 6 file with no SQLite sidecars is replaced atomically after the new copy is verified. Symlinks, non-regular paths, targets with `-wal`, `-shm`, or `-journal` sidecars or WAL headers, and non-Evidattice files are refused untouched.
- The copy keeps the recorded state: an open or incomplete run stays open or incomplete.
- The source is opened read-only, but SQLite may create or update its `-shm` file. Never delete WAL or SHM files yourself.
