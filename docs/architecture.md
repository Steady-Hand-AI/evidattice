# Schema 6 architecture

Evidattice captures explicit observations at the `model`, `host`, and `mcp` boundaries of a host application, stores them in one canonical schema 6 SQLite file, and reads that file back read-only. The host owns its native work; the recorder owns bounded capture and storage. The [one-page diagram](architecture.html) shows the same structure at a glance.

For autonomous coding agent onboarding see [Agent setup](agent-setup.md); for pytest and `BehaviorRecorder` walkthroughs see [Agent guide](agent-guide.md).

```text
host ──► AgentRecorder / BehaviorRecorder / pytest / adapters / Recorder / proxy
           ──► admission ──► FIFO writer ──► SQLite (schema 6)
                                                   │
                 CLI · Python · MCP server ◄── read-only readers ◄──┘
```

## Modules

Python modules live under `src/evidattice/`. Top-level `evidattice/__init__.py` exports `Recorder`, `RecorderError`, and `MISSING` directly and lazily re-exports `AgentRecorder`, `IntegrationError`, `BehaviorRecorder`, `assert_evidence`, `EvidenceReadError`, and `inspect`.

| Layer | Files | Responsibility |
|---|---|---|
| Host facades | `easy.py`, `behavior.py`, `pytest_scope.py` | `AgentRecorder`, `BehaviorRecorder`, and controller-only `pytest11` plugin over core `Recorder` |
| Public capture | `__init__.py`, `_recorder.py`, `_types.py`, `_config.py` | `Recorder`, scopes, receipts, admission, health, shutdown, TypedDict overloads |
| Capture preparation | `_capture.py`, `_artifacts.py`, `_values.py` | Validate/freeze JSON, 8 observation kinds (`model.*`, `host.*`, `cache.served`), comparison projections, retention, request manifests |
| Writer | `_storage.py` | Single write connection, directory path resolution, FIFO transactions, identities, finalization |
| Model adapters | `integrations/openai_chat.py`, `anyllm_ollama.py`, `_model_capture.py`, `_model_stream.py` | SDK translation, sync/async calls, streaming tool-call accumulation |
| MCP adapters | `integrations/mcp_client.py`, `mcp_session.py`, `mcp_session_legacy.py`, `_mcp_capture.py`, `_mcp_native.py` | MCP 1.x / 2.x SDK translation and operation lifecycle |
| Adapter guards | `integrations/_common.py` | Label/policy validation, single-use evidence objects, bounded losses |
| Readers & gate | `inspect.py`, `_inspect_*.py` | Read-only bounded readers, decision-aware `gate`, `diagnose`/`doctor`, `--text` views |
| Test helper | `testing.py` | Run-bound `assert_evidence` |
| MCP server | `_mcp_inspect.py` | Read-only inspection tools over stdio (closed or live WAL) |
| Proxy | `_proxy.py` | Stdio bridge with separate bounded observer and blocking parent stdio |
| CLI & snapshot | `cli.py`, `__main__.py`, `_snapshot.py` | Commands, directory selection, atomic portable copy |
| Helpers & schema | `demo.py`, `_logging.py`, `schema.sql` | Synthetic 4-run demo, contained logging, packaged canonical schema 6 SQL |

## Storage

| Table or view | Content |
|---|---|
| `runs` | One row per run: policy, declared coverage, health, close state |
| `turns` | One row per turn: conditions, host outcome, capture state |
| `events` | Ordered observations (`model.request`, `model.tool_call`, `model.response`, `host.dispatch`, `host.tool_result`, `host.operation`, `host.measurement`, `host.check`, `mcp.request`, `mcp.response`, `cache.served`) |
| `artifacts` | Payload records: retained text when content capture is on, sizes, hashes, redaction/omission facts |
| `operations` | One row per MCP operation from start to terminal state |
| `links` | Explicit relations between events, each committed with a witness event |
| `findings` | Reserved; nothing writes it |
| `observed_events` (view) | Authoritative events matching the run's declared coverage |
| `request_members`, `answer_occurrences` (views) | Ordered request membership and answer associations |

| Link relation | Meaning |
|---|---|
| `dispatch_source` | A `host.dispatch` names the model decision(s) it came from |
| `answers` | A submitted answer names its decision and, when observed, its result |
| `transformed_from` | Host-prepared material names its source |
| `inserted_into` | Prepared material was inserted at a verified pointer in a request |

## Invariants

- **Ownership:** The host owns native SDK work and client lifetimes; capture never gates native delivery after startup. One writer thread owns the write connection until close; readers use separate read-only connections. Recorders belong to their creator process.
- **Capture:** Values freeze outside the admission lock; admission checks capacity and queues atomically. Accepted means queued, not committed. Operation starts reserve completion capacity. Writer commits FIFO batches with one savepoint per bundle. Links are strictly explicit; comparisons use original values with a per-run HMAC key.
- **Close:** Close waits a finite timeout; only a joined writer and verified file report `portable`. Portable does not imply complete; a turn is `complete` only when ended with zero loss and no unfinished work.
- **Reading & gate:** Each reader call runs one bounded, read-only transaction with one deadline. `gate` evaluates the full run in one transaction, inferring decision-aware expectations (`model_responses >= 1` for 0-decision Q&A; `decision_accountability` + `answer_occurrences >= 1` when answerable tool decisions exist; `tool_calls >= 1` for proxy; `turns >= 1` for host-only) and treating unmet activity on open WAL runs as `UNKNOWN` (`run_open`). `snapshot` stages privately and publishes atomically. Recorded content is untrusted data.
- **Proxy:** One forwarding loop passes raw bytes unchanged with blocking parent stdio; a separate observer copies bounded frames and stops correlation without disrupting forwarding when request identity becomes uncertain.

Details: [Capture](capture.md), [Integrations](integrations.md), [Inspection](inspection.md), [Recording proxy](proxy.md).
