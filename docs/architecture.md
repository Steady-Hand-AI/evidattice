# Schema 6 architecture

Evidattice captures explicit observations at the model, host and MCP boundaries of a host application, stores them in one SQLite file, and reads that file back without changing it. The host owns its native work; the recorder owns bounded capture and its recording. The [one-page diagram](architecture.html) shows the same structure at a glance.

For pytest and `BehaviorRecorder` scenario recordings in the same schema 6 format, see the [agent guide](agent-guide.md).

```text
host ──► AgentRecorder / adapters / Recorder / proxy ──► admission ──► FIFO writer ──► SQLite (schema 6)
                                                                                          │
                              CLI · Python · MCP server ◄── read-only readers ◄───────────┘
```

## Modules

Python modules are under `src/evidattice/`.

| Layer | Files | Responsibility |
|---|---|---|
| Host facade | `easy.py`, `behavior.py`, `pytest_scope.py` | `AgentRecorder`, `BehaviorRecorder`, and the pytest11 plugin over core `Recorder`. |
| Public capture | `__init__.py`, `_recorder.py`, `_types.py`, `_config.py` | `Recorder`, scopes, receipts, admission, health, shutdown |
| Capture preparation | `_capture.py`, `_artifacts.py`, `_values.py` | Validate and freeze JSON, build envelopes, comparison projections, retention and request manifests |
| Writer | `_storage.py` | The single write connection, path resolution, FIFO transactions, identities, finalization |
| Model adapters | `integrations/openai_chat.py`, `anyllm_ollama.py`, `_model_capture.py`, `_model_stream.py` | SDK translation, model call lifecycle, stream accumulation |
| MCP adapters | `integrations/mcp_client.py`, `mcp_session.py`, `mcp_session_legacy.py`, `_mcp_capture.py`, `_mcp_native.py` | SDK translation, operation lifecycle |
| Adapter guards | `integrations/_common.py` | Label and policy validation, single-use evidence objects, bounded losses |
| Readers | `inspect.py`, `_inspect_*.py` | Read-only, bounded readers and their shared projections |
| Diagnosis and text | `_inspect_diagnostics.py`, `_inspect_text.py` | `diagnose` and the `--text` views |
| Gate | `_inspect_gate.py` | The complete-run verdict |
| Test helper | `testing.py` | `assert_evidence` |
| MCP server | `_mcp_inspect.py` | Read-only inspection tools over stdio |
| Proxy | `_proxy.py` | Stdio bridge with a separate bounded observer |
| CLI and snapshot | `cli.py`, `__main__.py`, `_snapshot.py` | Commands, directory selection, portable copy |
| Helpers | `demo.py`, `_logging.py` | Synthetic recordings, contained logging |
| Schema | `src/evidattice/schema.sql` (packaged via `pyproject.toml` package-data) | Schema 6 definition |

## Storage

| Table or view | Content |
|---|---|
| `runs` | One row per run: policy, declared coverage, health, close state |
| `turns` | One row per turn: conditions, host outcome, capture state |
| `events` | Ordered observations with kind, boundary and payload reference |
| `artifacts` | Payload records: retained text when kept, sizes, hashes, redaction and omission facts |
| `operations` | One row per MCP operation, from start to terminal state |
| `links` | Explicit relations between events, each committed with a witness event |
| `findings` | Reserved; nothing writes it |
| `observed_events` (view) | Authoritative events whose producer matches the run's declared coverage |
| `request_members`, `answer_occurrences` (views) | Ordered request membership and answer associations |

| Link relation | Meaning |
|---|---|
| `dispatch_source` | A host dispatch names the model decision it came from |
| `answers` | A submitted answer names its decision and, when observed, its result |
| `transformed_from` | Host-prepared material names its source |
| `inserted_into` | Prepared material was inserted at a verified place in a request |

## Invariants

**Ownership**

- The host owns native SDK work and client lifetimes. After startup, capture never gates native delivery.
- One writer thread owns the write connection until close. Readers open their own read-only connections.
- A recorder belongs to the process that created it.

**Capture**

- Values are frozen when they are exposed, outside the admission lock. Admission then checks capacity and queues atomically; a rejected capture publishes no identity.
- An accepted receipt means queued, not committed.
- An operation start reserves its completion, so a terminal event is not lost to a full queue.
- The writer commits in FIFO order, in batches, with one savepoint per bundle.
- Nothing is linked by name, argument, timing or equal text. Links are explicit, and a missing link stays missing.
- Comparisons use original values and a per-run HMAC key, whatever is retained.

**Close**

- Close waits a finite time and can time out while the writer continues.
- Only a joined writer and a verified file report `portable`. Portable does not mean complete.
- A turn is `complete` only if it ended, lost nothing and has no unfinished work.

**Reading**

- Every reader call is one bounded, read-only transaction with one deadline.
- Missing, cut-off or timed-out evidence is reported as unknown or as an error, never as success.
- The gate evaluates its whole run in one transaction; page and sample limits affect display only.
- Snapshot builds in a private staging directory and publishes the verified file once (without overwriting by default, or replacing an existing closed schema 6 file atomically with `--overwrite`).
- Recorded content is untrusted data.

**Proxy**

- One loop forwards raw bytes in order. A separate observer copies bounded frames and never blocks forwarding.
- When request identity becomes uncertain, correlation stops for that connection and forwarding continues.

Details: [Capture](capture.md), [Integrations](integrations.md), [Inspection](inspection.md), [Recording proxy](proxy.md).
