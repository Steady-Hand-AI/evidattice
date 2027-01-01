# Inspection

Read-only readers for Evidattice schema 6 recordings (application ID `0`, user version `6`), available as the Python `evidattice.inspect` module and the `evidattice` CLI (formats `mfr.inspect/1` and `mfr.diagnose/1`). They report what was recorded and what is unknown without modifying files, scoring answers, or guessing missing links.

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

Every function returns a plain dict, including for expected errors. `path` accepts a local schema 6 file or a directory (which selects the newest direct regular `.sqlite` file by DB or WAL modification time; only `evidattice mcp FILE` requires an explicit file). Omitting `run_id` selects the latest recorded run (returning `invalid_request` / `no_runs` on empty recordings). Omitting `turn_id` in `inspect.explain` selects the latest turn in that run. `inspect.payload` and `inspect.slice` require `artifact_id` and `request_event_id` — pass `artifact_id=...` / `request_event_id=...` (and `turn_id=...` on `inspect.explain`) as keyword arguments whenever omitting `run_id`. When `expect` and `min_activity` are omitted in `inspect.gate`, the policy is inferred from the recording's producers and decisions (`model+host` with 0 answerable decisions -> `{"model_responses": 1}`; with non-refused/non-deferred decisions -> `{"answer_occurrences": 1}` + `decision_accountability`; `mcp`-only proxy -> `{"tool_calls": 1}`; `host`-only `BehaviorRecorder`/pytest -> `{"turns": 1}`).

## Limits

| Limit | Default (range) |
|---|---|
| Encoded JSON result | 65,536 bytes (1,024 to 1,048,576) |
| Timeout per read | 10 s (up to 30) |
| `runs`, `find_turns` items | 50 (1 to 200) |
| `explain` | 50 calls; 200 `host_events`; 200 detail records |
| `slice` records / depth | 1,000 / 12 (1 to 1,000 / 0 to 12) |
| `payload` bytes | 4,096 (4 to 65,536) |
| `query` rows / SQL text | 200 (1 to 1,000) / 65,536 bytes |
| `query` value or row | 8,388,608 bytes |
| `check` witnesses | 10 per item |
| `diagnose` events | 50 (1 to 200) |
| Display string | 512 bytes |
| Cursor | 8,192 characters |
| Diagnostics | 20 `unknowns`, 20 `cutoffs`; the rest are counted |

Each read gets its own timeout deadline.

## Result envelope

```json
{"format": "mfr.inspect/1", "operation": "explain", "ok": true,
 "scope": {"run_id": "r_...", "turn_id": "t_..."}, "data": {},
 "unknowns": [], "cutoffs": [], "diagnostics_omitted": {"unknowns": 0, "cutoffs": 0},
 "error": null, "untrusted_content": true}
```

- `ok: true` means the read completed (a failing `check` or `gate` still has `ok: true`). On error: `ok: false`, `data: null`, `error: {"code", "reason", "message"}`.
- Non-empty `unknowns` / `cutoffs`, non-zero `diagnostics_omitted`, or `has_more: true` indicates an incomplete view. IDs and cursors are never clipped; required output exceeding the byte budget returns `limit_exceeded`.

| Error code | Exit | Meaning |
|---|---:|---|
| `invalid_request` | 1 | Bad arguments, refused destination, no recorded runs (`no_runs`) |
| `unknown_run`, `unknown_turn`, `unknown_event`, `unknown_artifact` | 1 | ID not in the selected scope |
| `cursor_mismatch` | 1 | Invalid cursor, or its query changed |
| `payload_omitted` | 1 | Artifact has no retained body |
| `content_disabled` | 1 | `payload` or `query` under `no_content` |
| `sql_rejected` | 1 | Statement, function, binding or result type not allowed |
| `query_timeout` | 1 | Read deadline expired |
| `limit_exceeded` | 1 | Result cannot fit its byte cap |
| `incompatible_schema` | 3 | Unsupported application ID or schema version, or invalid recording schema |
| `recording_unreadable` | 3 | Missing, unreadable or corrupt file |
| `recording_open_wal` | 3 | Recording is still open and could not be read |

Exit `0` is success. `check` and `gate` exit `2` on failure, otherwise `4` on unknown (fail outranks unknown). Interrupt is `130`.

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

- `text_equal` compares the recorded MCP or local `attempt.call`/`attempt.acall` result text against the submitted answer text; `forwarded_changed` compares model-chosen vs host-dispatched arguments. Both rely solely on explicit links and stay `null` when unavailable.
- Answer `origin` is `mcp`, `local`, or `unavailable`. `no_content=True` nulls `conditions` and refuses `payload` and `query`.

## `runs` and `find_turns`

`data = {"items": [...], "next_cursor": str | null, "has_more": bool}`. Runs order by `(started_at, run_id)`, turns by `(started_at, turn_id)`. A turn item is `{"turn", "counts", "flags"}`.

- `counts`: `events, observed_events, model_calls, model_requests, model_responses, decisions, operations, request_members, input_answers, produced_answers`.
- `flags`: `tool_error` (`tool_error`, `protocol_error`, `transport_error`, `timeout`, or `local_error`), `text_mismatch` (`text_equal: false`), `unattributed_operation` (`tools/call` with `link_basis: none`), `forwarded_change` (dispatched args differ from model decision).
- `filters`: `condition_key`, `host_outcome`, `capture_state`, and the four flags (AND-combined). `last=True` returns the newest matching turn.
- **Text views & proxy recordings:** `turns --text` renders non-null `outcome=` and `dataset_item=` on each turn header. On unfiltered MCP-only proxy recordings, `evidattice turns FILE --text` lists bounded recorded MCP operations and `evidattice turns FILE --last --text` shows the single latest recorded MCP operation (while turn filters such as `--host-outcome` / `--cursor` and JSON `find_turns` keep `items: []`).

## `explain`

`data = {"turn", "counts", "flags", "calls", "host_events", "unassigned_operations", "detail"}`. Each call summary carries `model_call_id, request_event_ids, response_event_ids, decision_event_ids, operation_ids, complete`.

- `host_events` contains up to 200 metadata-only `host.operation`, `host.measurement`, and `host.check` records (`event_id`, `sequence`, `kind`, `name`, `state`, `complete`, `payload_ref`, plus any non-null `duration_ms`, `error_type`, `rerun`, `unit`, `value_type`, `reason` without reading artifact bodies).
- `explain --text` renders non-null `outcome=` and `dataset_item=` on the turn header, lists `host_events` in overview mode, and suppresses the `--model-call ID` hint when `calls` is empty.

With `model_call_id`, `detail` includes `events, operations, links, artifacts, members, input_answers, produced_answers, dispatches, totals` (`totals` gives uncapped sizes before the 200-record limit).

## `diagnose` and `doctor`

Returns `format: "mfr.diagnose/1"` with `data = {run, diagnostics, preparations, evaluated_events, event_limit, events_remaining, diagnostics_omitted, preparations_omitted, whole_run_verdict: "not_evaluated"}`.

- Lists bounded capture gaps — including `unanswered_decision` (an authoritative `model.tool_call` with no recorded answer occurrence and no `refuse`/`defer` `host.dispatch`), `unknown_binding`, `unattributed_operation` (whose `location` includes recorded operation `name` and `status` alongside `operation_id` and `event_id`), `observation_incomplete`, `run_not_clean`, and `capture_rejected`.
- Never gives a verdict: an empty diagnostic list is not a pass.
- Each preparation entry reports `state` (`matches`, `differs`, `unknown`), `prepared_text_equal`, `raw_text_equal`, `reason`, `source_count`, `unavailable_sources`, and `semantic_equivalence: "not_verified"`. Declared preparation never clears raw `text_mismatch`.

## `check`

Integrity and availability of one run: `data = {run, status, items, stats, required_failures, required_unknowns}`. Nine items (`coverage.model`, `coverage.host`, `coverage.mcp`, `capture_health`, `artifact_storage`, `request_structure`, `operation_lifecycle`, `links`, `answer_bindings`):

| Item | Fails when | Unknown when |
|---|---|---|
| `coverage.model`, `coverage.host`, `coverage.mcp` | Boundary is in `expect` with no producer | Declaration is missing or malformed |
| `capture_health` | Events dropped or writer failed | Run is open/unclean, or a turn is incomplete |
| `artifact_storage` | Retained body contradicts length or hash | Metadata cannot be verified |
| `request_structure` | Stored request manifest is malformed | Manifest is missing, omitted, or partial |
| `operation_lifecycle` | Start and end contradict each other | Operation never finished |
| `links` | Link has wrong kind, order, or shape | Endpoint was not observed |
| `answer_bindings` | Binding contradicts the record | Binding is unresolved or unavailable |

`check --text` prints `Run "..."  close="<state>"`, `CHECK STATUS`, stats, and items. `check` does not fail on text mismatches (it counts them in `stats.text_mismatch`).

## `gate`

Complete-run verdict (`data.status`: `pass`, `fail`, or `unknown`). In the [demo directory](#cli), this prints `pass`:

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

- **Decision-aware auto-profile:** When `expect` and `min_activity` are omitted, CLI `gate`, MCP `gate`, `inspect.gate`, and `assert_evidence` infer the policy from recorded producers and decisions (visible in `data.expectations`):
  - `model+host[+mcp]` with **0 answerable tool decisions** (direct Q&A or all decisions refused/deferred): requires `{"model_responses": 1}`, and infers `boundaries=["host", "model"]` when `producers.mcp == "easy.mcp"` has zero MCP events/operations.
  - `model+host[+mcp]` with **non-refused/non-deferred tool decisions**: requires `{"answer_occurrences": 1}` and enforces `decision_accountability` (every authoritative `model.tool_call` must be answered in a later `model.request` or linked to a `refuse`/`defer` `host.dispatch`; dropped decisions fail with `unanswered_decision`).
  - `mcp`-only proxy: requires `{"tool_calls": 1}`.
  - `host`-only (`BehaviorRecorder` / pytest): requires `{"turns": 1}` and checks turn outcomes, `host.operation`, and `host.check` events. When every non-rerun completed host turn has `host_outcome == "skipped"`, `gate` still passes (exit `0`), sets `data.all_turns_skipped = true`, and prints an explicit skipped-turns note in `gate --text`.
- **Live open WAL runs (`close_state == "open"`):** Unmet `minimum_activity` (and unanswered decisions with no subsequent request yet) classify as `UNKNOWN` (`run_open`, exit `4`) instead of `FAIL` (exit `2`). Text headers print `Run "..."  close="open"`.
- **Custom policy:** `expect` accepts `model+host+mcp`, `model+host`, `mcp`, or `host`. Custom `min_activity` needs at least one positive count (and at least one positive non-turn count when `model` is expected).
- **Answer verification:** Passing requires expected coverage, clean capture health, complete turns, valid links and matching text (or validated declared preparation) for every submitted answer, and attributed `tools/call` operations when model/host are in scope. A completely recorded tool error is not a failure.
- **Local tools:** Text results from `attempt.call` / `attempt.acall` compare directly; non-comparable local dispatches stay `UNKNOWN` unless `answers="mcp"` (`--answers mcp`) is set (which excludes validated local answers only, requires at least one MCP answer, and reports `excluded_count`).
- Evaluated over the whole run in one read transaction. `gate --text` prints `VERDICT:`, scope, `Expected:`, `Actual:`, `Run "..."  close="..."`, and witnesses.

## `slice`, `payload`, and `query`

- **`slice`:** Breadth-first link traversal behind one `request_event_id`. `data = {root_request_event_id, runs, turns, events, operations, links, artifacts, members, answers, complete, frontier}`.
- **`payload`:** `data = {artifact, offset, returned_bytes, total_bytes, text, next_offset}` over UTF-8 character boundaries of retained artifact text.
- **`query`:** `data = {columns, rows, returned_rows, has_more}` for one read-only `SELECT` or `WITH` statement (no `PRAGMA`, `EXPLAIN`, `VALUES`, writes, or raw BLOBs; convert with `hex`). Schema tables live in `src/evidattice/schema.sql`; `observed_events` is the authoritative view. Allowed SQL functions: `abs, avg, count, sum, total, min, max, round, coalesce, ifnull, nullif, length, lower, upper, substr, substring, trim, ltrim, rtrim, replace, instr, printf, format, typeof, hex, quote, unicode, char, like, glob, json, json_valid, json_extract, json_type, json_array_length, json_array, json_object, json_group_array, json_group_object, ->, ->>`.

## CLI

With the [base install](agent-guide.md#install) active, run this in a POSIX shell. The demo writes four tagged runs into one portable schema 6 file (with `faithful` latest):

```sh
demo_parent=$(mktemp -d)
evidattice demo --output-dir "$demo_parent"
DEMO="$demo_parent/evidattice-demo.sqlite"
evidattice gate "$DEMO" --text
evidattice doctor "$DEMO"
evidattice doctor "$DEMO" --json
```

Expect `VERDICT: PASS`. `doctor` defaults to text; `runs`, `check`, `turns`, `explain`, and `gate` default to JSON. All six accept mutually exclusive `--json` and `--text`.

### Files and directories

Every `DB` input below accepts a schema 6 file or a directory (including `snapshot` source), ranking direct regular `.sqlite` files by newest database or WAL modification time.

For automation, pass an explicit schema 6 file (or decode the JSON path printed on stderr after `Selected recording: ` when passing a directory). Python `inspect.*` readers and `assert_evidence` also accept directories using the same newest-`.sqlite` selection; only `evidattice mcp FILE` requires an explicit file. Check the [closed pytest recording with SQLite](agent-guide.md#record-a-test-with-pytest).

### Options by command

All `DB` commands accept `--timeout` (default `10`, range `(0, 30]`). Omitting `--run` selects the latest recorded run.

| Command | Output | Options besides `--timeout` |
|---|---|---|
| `runs DB` | JSON or `--text` | `--limit`, `--cursor`, `--json`, `--text`, `--max-output-bytes`, `--no-content` |
| `turns DB` | JSON or `--text` | `--run`, `--limit`, `--cursor`, `--json`, `--text`, `--last`, `--condition-key`, `--host-outcome`, `--capture-state`, `--tool-error`, `--text-mismatch`, `--unattributed-operation`, `--forwarded-change`, `--max-output-bytes`, `--no-content` |
| `explain DB` | JSON or `--text` | `--run`, required `--turn ID` or `--last`, `--model-call ID`, `--json`, `--text`, `--max-output-bytes`, `--no-content` |
| `doctor DB` | Text or `--json` | `--run`, `--turn ID` or `--last`, `--limit`, `--json`, `--text`, `--max-output-bytes`, `--no-content` |
| `check DB` | JSON or `--text` | `--run`, `--expect`, `--json`, `--text`, `--max-output-bytes`, `--no-content` |
| `gate DB` | JSON or `--text` | `--run`, `--expect`, `--answers`, `--json`, `--text`, `--min-turns`, `--min-model-requests`, `--min-model-responses`, `--min-decisions`, `--min-tool-calls`, `--min-answer-occurrences`, `--max-output-bytes` |
| `slice DB REQUEST_EVENT_ID` | JSON | `--run`, `--limit`, `--max-depth`, `--max-output-bytes`, `--no-content` |
| `payload DB ARTIFACT_ID` | JSON | `--run`, `--offset`, `--max-bytes`, `--max-output-bytes`, `--no-content` |
| `sql DB SQL` | JSON | `--params JSON`, `--limit`, `--max-output-bytes`, `--no-content` |
| `snapshot DB OUT` | JSON | `--overwrite` (atomically replace an existing closed schema 6 file) |

- `runs --text` prints `demo_case` and bounded environment tags unless `--no-content` is passed. Passing both `--json` and `--text` returns `invalid_cli` with exit `1`.
- `schema` prints the full JSON contract (all 11 Python readers, limits, exit codes, and auto-profile metadata). `demo` accepts `--output` (file or directory) or `--output-dir`.
- [MCP inspection](mcp-inspection.md) takes `--allow-content`; [proxy](proxy.md) takes `--record`, `--require-recording`, and `--capture` before `--`. Reader usage errors exit `1`; `proxy` and `demo` usage errors exit `2`. `python -m evidattice` runs the same CLI.

## Investigate a demo recording

Use `DEMO` and the `--run` IDs printed by `evidattice demo` from the [CLI example](#cli) or [Agent guide](agent-guide.md#read-a-failing-verdict). Keep gate flags, capture settings, and preparation declarations fixed when investigating.

```sh
evidattice gate "$DEMO" --run "$FAITHFUL" --text   # exit 0
evidattice gate "$DEMO" --run "$INCOMPLETE" --text   # exit 4
```

On the mutated run whose gate fails (exit `2`), both `check` and `doctor` exit `0`:

```sh
evidattice check "$DEMO" --run "$MUTATED" --expect model,host,mcp   # exit 0
evidattice doctor "$DEMO" --run "$MUTATED"   # exit 0
```

`check` counts the mismatch in `data.stats.text_mismatch`; `doctor` prints:

```text
No diagnostic items in this bounded view; this does not establish complete capture.
```

In the demo's `mixed` run, the synthetic local answer has no comparable result payload linked, so default `gate` returns `UNKNOWN` while `--answers mcp` passes (local text tools via `AgentRecorder`'s `attempt.call`/`attempt.acall` compare directly and pass the default gate):

```sh
evidattice gate "$DEMO" --run "$MIXED"   # exit 4
evidattice gate "$DEMO" --run "$MIXED" --answers mcp   # exit 0
```

Pass an explicit file (and `--run` for an earlier run) so every step inspects the exact same recording:

```sh
evidattice runs "$DEMO"   # exit 0
evidattice turns "$DEMO" --run "$MUTATED" --last --text   # exit 0
evidattice explain "$DEMO" --run "$MUTATED" --last --text   # exit 0
evidattice explain "$DEMO"   # exit 1
evidattice runs "$demo_parent/missing.sqlite"   # exit 3
```

1. `runs FILE` lists `data.items[].run_id`.
2. `gate FILE --run RUN` reports `data.status` and failing/unknown items.
3. `turns FILE --run RUN` lists `data.items[].flags` and `turn.turn_id`.
4. `explain FILE --run RUN --turn TURN` (or `--last`) lists `data.calls[].model_call_id`.
5. Add `--model-call CALL` to inspect `data.detail.input_answers[]` and event `payload_ref`s.
6. `payload FILE ARTIFACT --run RUN` reads retained text (compare the later call's `message_artifact_id` against the earlier call's `mcp.response` `payload_ref`).

```text
evidattice explain FILE --run RUN --turn TURN --model-call CALL
evidattice payload FILE ARTIFACT --run RUN
```

Report the file, run, gate flags, verdict and exit code, event IDs, and any `unknowns` or `cutoffs`.

## `snapshot`

`evidattice snapshot DB OUT` and `inspect.snapshot(path, output, *, timeout=10.0, overwrite=False)` copy a recording (including an active WAL file) into a portable file: `data = {output_path, journal_mode: "delete", verified: true, source_run_states: [{run_id, close_state}]}`.

- Default (`overwrite=False`) refuses existing `OUT`. With `--overwrite` (`overwrite=True`), an existing closed Evidattice schema 6 file with no sidecars is replaced atomically after verification; symlinks, WAL targets, sidecars, and non-Evidattice files are refused untouched.
- Open or incomplete runs keep their recorded state. Never delete `-wal` or `-shm` files by hand.
