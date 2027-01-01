# Changelog

## Unreleased

## 0.6.0

- Unify all recorders onto canonical 7-table SQLite schema 6 (`application_id=0`, `user_version=6`). `BehaviorRecorder` and the `evidattice.pytest_scope` (`pytest11`) plugin now record `host.operation`, `host.measurement` and `host.check` observations on core `Recorder` without touching the MCP `operations` table; schema 7 (`schema_behavior.sql`), sidecar/shard pytest modules, `adapters.py` and dead compatibility modules are retired. `pytest -n` runs controller-only with zero worker SQLite files.
- Default `Recorder`, `AgentRecorder`, `BehaviorRecorder` and `evidattice proxy` to multi-run `mode="append"` on existing verified Evidattice files (with opt-in `mode="exclusive"` and atomic in-place `mode="overwrite"`; foreign files, 0-byte files and symlinks are refused untouched). Resolve directory and trailing-separator paths uniformly across writers (`Recorder`, `AgentRecorder`, `evidattice demo --output`, `evidattice proxy`) and readers (CLI, Python `inspect.*` and `assert_evidence`), while keeping `evidattice mcp FILE` explicit-file-only with read-only live WAL and appended-run support.
- Write all four `demo_case` runs into one `evidattice-demo.sqlite`, default CLI and Python readers to the latest run (with Python `inspect.explain(path)` defaulting to the latest turn when `turn_id` is omitted, while CLI `evidattice explain FILE` requires `--turn ID` or `--last`), and add safe `--overwrite` to `evidattice snapshot` / `inspect.snapshot`.
- Default `AgentRecorder` to `path="evidattice.sqlite"` (preserving `AgentRecorder(None)` and `enabled=False` as zero-file no-ops), `capture="content"` and `all_model_calls_recorded=True`, and default `evidattice proxy` to `--capture content` while preserving blocking parent stdio via `select.PIPE_BUF` write slicing and `evidattice proxy:` stderr diagnostics.
- Improve SDK and facade ergonomics: `tool_call_id` auto-correlation on `attempt.answer(...)`, sync/async OpenAI and `any-llm` `create=` routing (including non-streaming `finish_reason="stop"` and `empty_choices` capture), streaming `call.tool_calls` with assembled `ModelDecision` metadata and 1-arg `call.choice(tc)` delta backfill plus 2-arg `tool_call_id=`, `choice.refuse()` and `choice.defer()` disposition helpers, zero-SDK `attempt.answer_mcp(...)` / `choice.answer_mcp(...)`, `Conversation.turn(..., conditions=...)`, stateless MCP 1.x/2.x auto-detection in `AgentRecorder.mcp()` and lazy top-level exports on `evidattice`.
- Make `inspect.gate`, `evidattice gate`, MCP `gate` and `assert_evidence` decision-aware and auto-profiling (`model_responses >= 1` for 0-decision Q&A runs, `answer_occurrences >= 1` when non-refused/non-deferred tool decisions exist, `tool_calls >= 1` for MCP-only proxy runs, `turns >= 1` for host-only `BehaviorRecorder`/pytest runs), verify text-comparable local `attempt.call` / `acall` answers automatically, enforce `decision_accountability` (with `unanswered_decision` in `doctor`), and report unmet activity on live open WAL runs (`close_state="open"`) as `UNKNOWN` (`run_open`, exit 4) with `close=` in text headers.
- Provide mutually exclusive `--json` and `--text` flags across `runs`, `check`, `doctor`, `turns`, `explain` and `gate`, expose complete operation metadata in `inspect.schema()`, retain post-close `.run_id` on `Recorder`, `AgentRecorder` and `BehaviorRecorder` for run-bound `assert_evidence(rec)`, package schemas under `src/evidattice/` with standard `pyproject.toml` package-data and verify zero-error `mypy` across `src/evidattice` in working-tree CI.

## 0.5.28

- Follow the README or CLI help to read closed pytest and `BehaviorRecorder` files with SQLite. Use an explicit schema 6 file for automated inspection.
- Invoke the callable returned by `worker(handler)` before waiting for queued work. The guide now shows the missing step.
- Follow the MCP host example through the second model request. The guide explains model coverage and what happens when the proxy reuses a file.
- See a readable error for invalid `--max-output-bytes` values in text mode, even with a limit of zero. An invalid text limit takes precedence over an empty directory and exits 1. JSON output is unchanged.

## 0.5.27

- Start from the README with separate examples for pytest, Python, MCP and the CLI. Each works from an installed package without a checkout.
- Run an ordinary pytest test and read its call outcome from SQLite. The Python example shows a decimal subtotal and a missing measurement.
- Launch the MCP inspector independently of the proxy and read `gate` from a closed demo recording.
- Add examples and exit guidance to `schema`, `demo` and `proxy` help. Clarify `doctor --json`, per-read timeouts and directory selection.

## 0.5.26

- Opt in to `BehaviorRecorder` for schema 7 scenario events, typed measurements, their sources and coverage. The [agent guide](docs/agent-guide.md) reads a detached copy and shows why a truncated count is unknown (`NULL`) even when the application commits both rows.
- Attribute observations to pytest attempts and approved scenario variants with `evidattice.pytest_scope`. Incomplete parameter mappings stay local.
- Observe HTTP attempts, SQLite and PostgreSQL transactions, bounded reads of committed state, worker queues and committed effects in a simulated sink through explicitly supplied local adapters. The application retains its own return values and exceptions.
- Keep schema 6 for MCP host inspection. Legacy CLI readers refuse schema 7 with `incompatible_profile` (exit 3).
- Add `docs/agent-guide.md`: commands, exit codes, JSON fields, MCP call order and host configuration for agents. Tests run the committed-row walkthrough, first-use example and CLI commands marked with exit codes.
- Shorten the documentation. `docs/agent-workflow.md` is merged into the agent guide, `docs/examples.md` replaces `docs/openai_mcp.md` and `docs/tool_roundtrip.md`, and `docs/architecture.html` is a one-page diagram. README examples use directory destinations so a restarted host records again.
- `AgentRecorder` logs each kind of integration mistake once at `WARNING` on `evidattice.easy`. Strict mode reports `conversation_unavailable`, not `turn_required`, when the conversation is unavailable.
- MCP inspection tools carry titles, read-only annotations and argument descriptions. The server instructions give the call order. Argument errors and startup refusals say what is wrong.
- `evidattice gate FILE` works without flags: it defaults to `--expect model,host,mcp --min-answer-occurrences 1` and states the applied policy in its result. `evidattice` with no arguments prints where to start, command summaries are in plain words, and `evidattice demo` prints shorter commands.
- Only the MCP `gate` tool returns a verdict. It uses the same defaults as the CLI and reports PASS, FAIL or UNKNOWN. On a single-run recording, every tool accepts calls without `run_id`.
- Command-line usage errors name the argument to fix; every subcommand's `--help` documents its arguments, exit codes and one example. Gate text adds `Expected:` and `Actual:` lines, prints caveats only when they apply and each `UNKNOWN:` line once. JSON output is unchanged.

## 0.5.25

- Rename the distribution, Python package and sole installed command to `evidattice`, with repository `Steady-Hand-AI/evidattice` and MCP inspection server name `evidattice-inspection`.
- Document migration from `mcp-flightrecorder`, `mcp_flightrecorder` and `fr`, including imports, launch commands and logging configuration.
- Preserve capture and inspection behavior, SQLite schema 6, serialized identifiers, comparison digests and optional SDK contracts. Keep historical release entries under their original names.

## 0.5.24

- Add a complete source-shipped OpenAI and MCP example using the existing facade, with deterministic peers, preserved text-block formatting and independent evidence/application checks.
- Add a matching pinned-package and source-archive walkthrough that keeps native host responsibilities and preparation limits explicit.

## 0.5.23

- Add `testing.assert_evidence` for ordinary tests, using the existing gate once. Return passing evidence, raise `AssertionError` for completed FAIL or UNKNOWN, and preserve reader reasons in `EvidenceReadError` for unavailable results.
- Keep all-answer comparison as the default. Explicit local-tool allowance excludes only validated local comparisons while preserving missing or ambiguous MCP evidence and independent failures.
- Add a source-shipped regression example that runs the current host afresh and checks evidence and application behavior independently. Document a pinned package and matching source recipe with standard-library tests.

## 0.5.22

- Add the SDK-free installed demo with four synthetic recordings, complete investigation commands and the `mcp-flightrecorder` CLI alias alongside `fr`.
- Add explicit MCP answer scope and bounded readable gate verdicts. Exclude only validated local result-text comparisons; preserve default policy, raw comparison facts and independent failures or unknowns.
- Support fresh directory destinations for the facade and proxy, including supported trailing separators, and optional strict proxy initialization before child launch. Keep writer reservation and default fail-open forwarding unchanged.
- Add CLI directory selection and readable MCP-only operation views without inventing host turns or changing JSON turn results. Document file/run identity, scope, uncertainty and the SDK-free host example with release-pinned public links.

## 0.5.21

- Add `fr proxy --record FILE -- SERVER_COMMAND ...` for one POSIX stdio client and child, forwarding native bytes unchanged while a separate bounded observer captures selected MCP tool requests and responses.
- Default proxy recordings to metadata retention, with explicit content opt-in and a forwarding-only mode. Preserve MCP-only coverage without inventing host turns, model decisions or dispatch attribution.
- Keep capture refusal, observation limits and writer failures separate from native forwarding. Preserve opaque traffic, explicit request IDs, out-of-order results, modern input-required exchanges and legacy reverse traffic, with bounded EOF/interruption cleanup.
- Add a deterministic server and public recording/inspection walkthrough, including separate metadata and content examples using the existing bounded readers and MCP inspector. Preserve schema 6 and zero core dependencies.

## 0.5.20

- Add optional `fr mcp` stdio inspection of one operator-selected stable portable recording, with five metadata tools, one schema resource and explicit payload access only under `--allow-content`.
- Expose the existing portable-copy implementation as `inspect.snapshot`, sharing the CLI's destination ownership, deadline and result rules.
- Add `inspect.gate` / `fr gate` with explicit coverage and activity expectations, complete-population evaluation in one read transaction, and distinct pass, fail and unknown outcomes. Reuse validated preparation without changing raw mismatch facts.
- Add an actual MCP subprocess client walkthrough. Keep core inspection, snapshot and gate SDK-free; preserve capture contracts, SQLite schema 6 and existing inspection behavior.

## 0.5.19

- Add `AgentRecorder` with caller-owned conversation history, explicit selected attempts, stable replay keys and prepared text snapshots over the existing JSON/OpenAI and modern MCP boundaries. Preserve host selection, native execution, retry and stream ownership.
- Add bounded `inspect.diagnose` / `fr doctor`, readable `turns` and `explain` views, and explicit latest-turn selection. Explain validated preparation separately while preserving existing inspection JSON, raw mismatch flags and statistics.
- Reject recorder use from a foreign process before recorder-owned locks or storage access, and clean up failed construction only when file ownership is established. Keep fresh-worker lifecycle and fresh-path recovery explicit.
- Add the integration concepts/recipes and facade demo without changing schema 6 or adding core runtime dependencies.

## 0.5.18

- Add a deterministic SDK-backed model → selected MCP tool → prepared answer example with capture-on/off comparison and a guided `fr turns` / `fr explain` investigation. Preserve the SDK-free quickstart and existing capture/inspection contracts.

## 0.5.17

- Add opt-in OpenAI response usage capture for provider-reported prompt, cache-read and cache-write counts independently of body retention, including metadata mode. Preserve unknowns as null and explicit zeros, with a timeline query through the existing `fr sql` command.
- Confirm registry and GitHub release visibility with bounded read-only retries after uploads and publication, preserving exact identities and downloaded-byte checks without repeating mutations.

## 0.5.16

- Add canonical repository, issue-tracker and documentation links; clarify source installation and public test recipes.
- Exclude local planning, agent instructions, credentials and generated evidence from source distributions.
- Make snapshot-path and SQL-formatting tests portable across macOS path aliases and SQLite versions without changing runtime behavior.
- Require Python 3.11+ and preserve host exceptions and scope attribution when turn/dispatch cleanup runs in a foreign context.
- Separate stream raw-chunk and pending-tool retention into independent 1,048,576-byte pools, preserving complete tool observations after raw-body overflow.
- Cap query-only SQLite values and encoded rows at 8,388,608 bytes, with explicit native too-big errors and successful formatting NULL preserved.

- Replace closure's correlated response lookup with a run-scoped NULL-safe set query, retaining duplicate and unscoped unfinished requests.
- Reuse one lazy calling-thread identity reader per capture preparation, with fresh autocommit statements and cleanup before admission; preserve the 512-entry committed cache and receipt semantics.
- Bound per-read immutable-fact caching at 8 MiB / 4,096 entries / 1 MiB per entry; keep occurrence-specific completeness, repeated diagnostics and authoritative first-witness fallback after minimum eviction.
- Avoid discarded request-member projections in turn totals while preserving row order and display diagnostics; validate links before operation checks displace membership-prefix cache facts.
- Count turn answers through the shared occurrence traversal without discarded public dictionaries; reuse the current request structure only for matching witness validation, preserving both answer passes, diagnostics and cache bounds.
- Expose a validated per-read timeout on check, find_turns, explain, payload and slice, forwarding it through both CLI reads when run selection is implicit.

- Move the eight technical control-flow diagrams into the architecture documentation and remove repository agent instructions from source distributions.
- Correct sequence-diagram message punctuation so all eight detailed flows render with Mermaid without changing control-flow meaning.
- Compare recorded and producer SDK versions independently against installed distribution metadata.
- Replace sandbox-specific selector polling in test support with standard asyncio while preserving existing watchdogs, native outcomes and cleanup.
- Show direct capture, independent snapshot publication and per-invocation reader ownership in the architecture guides; keep the offline diagram readable and keyboard-scrollable on narrow screens.
- Use one selected interpreter in development commands, distinguish the 18 core and ten integration modules, and describe current public contracts without obsolete assignment or pinned-SDK wording.
- Preserve library behavior, public interfaces, SQLite schema 6 and `mfr.inspect/1`.

## 0.5.15

- Remove exact build-backend and public optional-SDK version pins. Keep the dependency-free core and the deliberate MCP 1.x `<2` boundary for the legacy session adapter.
- Replace seven large, hash-locked transitive requirements files with small direct-dependency lists; optional host profiles remain isolated and require genuine SDK testing.
- Document a latest-stable, GIL-enabled CPython 3.15 core qualification procedure separately from SDK-specific tests, without imposing a Python 3.12 development gate. Preserve runtime behavior, SQLite schema 6 and `mfr.inspect/1`.

## 0.5.14

- Classify cyclic source and destination symlinks consistently as `invalid_request/invalid_path` on supported Python versions, while preserving missing source and fresh destination behavior.
- Keep existing snapshot private staging, exclusive publication, no-public-unlink ownership, schema 6 and `mfr.inspect/1` unchanged.

## 0.5.13

- Detect a destination SQLite sidecar visible immediately after successful exclusive snapshot publication. Return `recording_unreadable/destination_finalize` instead of a false verified-success status; the public main may already exist and no public path is deleted.
- Add deterministic `-wal`, `-shm` and `-journal` interleavings at the native-link boundary. The final sidecar check is best effort for shared-directory writers, not an atomic multi-path lock. Keep schema 6, `mfr.inspect/1`, and the SDK boundaries unchanged.

## 0.5.12

- Remove the public main-file cleanup TOCTOU: finish SQLite backup, DELETE conversion, read-only verification and bounded result preparation in private same-parent staging, then publish the verified main with one exclusive hard link. No unsuccessful or interrupted path unlinks a public output pathname.
- Preserve competing main-file and destination suffix bytes at backup, interruption and publication boundaries. Keep foreign sidecars, source bytes, error envelopes and timeouts; add deterministic race tests, plus updated snapshot/logging cleanup assertions.
- Update M07 and inspection/architecture contracts for late publication. No change to schema 6, `mfr.inspect/1`, SDK adapters or dependency pins.

## 0.5.11

- Fix snapshot cleanup ownership: SQLite backs up/finalizes in a private staging directory, while the public output main is created exclusively and published through its retained descriptor. Public `-wal`, `-shm` and `-journal` names are never cleanup targets without ownership proof.
- Preserve independently created sidecars after main reservation on copy failure or interruption; retain no-clobber, live-source backup, verified portable DELETE output, deadlines and error envelopes. Cover all three suffix races and genuine private SQLite sidecar cleanup with installed-path regression tests.
- Update the agent map and snapshot contract to distinguish the owned output inode and private staging files from unrelated public sidecars. No SQLite schema, reader-format or SDK changes.

## 0.5.10

- Keep `examples/` focused on concise host-attachment recipes and an SDK-free `quickstart.py`.
- Move long deterministic recording producers to `tests/producers/` without changing their recording scenarios.
- Refresh README, testing instructions, integration links and HTML architecture navigation for the new layout.
- No capture, storage, inspection or SDK adapter behavior changes.

## 0.5.9

- Add standard Python module logging for recorder lifecycle, capture loss, writer failures, adapter evidence losses, inspection errors and snapshot outcomes. Keep application configuration and output ownership external; omit captured content and raw exceptions.
- Bound repeated capture warnings and unchanged close results. Contain ordinary application-handler failures, emit outside admission/retry locks and read transactions, and distinguish portable storage from complete capture.
- Give capture one result/logging boundary and consolidate reader/snapshot SQLite error translation without changing deadline precedence.
- Preserve the recorded comparison reasons `invalid_raw_arguments`, `conflicting_arguments` and `text_paths_unavailable` in inspection output instead of replacing them with `digest_unavailable`.
- Add behavioral logging regressions for content privacy, handler failure, concurrent loss reporting, ownership, cleanup and native result/error/cancellation preservation. Align the Markdown and HTML architecture guides with the new logging boundary.

## 0.5.8

- Restore recursive validation in original-comparison encoding, correcting the deep raw-argument token/reason regression introduced by the 0.5.7 copy removal; add two public regression cases.
- Correct five published-wheel hashes in four compatibility locks without changing package versions or the FastMCP source pins.
- Remove remaining unused native-test explanation queries, duplicate hashing/copying and report metadata, plus three redundant integration-fixture assertions.
- Make the newly created disposable testing environment readable by the ordinary-user media probe while preserving its UID-drop capability check and the actual media-permission boundary.

## 0.5.7

- Remove the unused capture, slice and snapshot reference implementations and migrate five useful cases to the installed public API/CLI tests.
- Move independent core/integration scenario assertions into ordinary pytest tests and six small shared helpers; remove the three standalone verification programs and their obsolete interface tests.
- Encode and hash already-owned JSON directly. This introduced the deep raw-argument comparison regression corrected in 0.5.8; retention and digest framing remained unchanged.
- Remove 61 unread compatibility-report writes and their dead support code; preserve the six consumed IPC files and native behavioral checks.
- Replace the stream detector self-test with cancellation before the first consumed chunk; remove the unsupported high-level FastMCP failure requirement.
- Reuse existing async fixtures while preserving the two-, four- and 45-second case watchdogs and FastMCP's 30-second default.
- Update current source maps and installed-wheel testing instructions. Public signatures, SQLite schema 6, inspection format `mfr.inspect/1` and SDK dependency pins remain unchanged.

## 0.5.6

- Reduce the distribution to current source, useful examples, meaningful tests, dependency profiles and current documentation.
- Remove accumulated handoffs, audit ledgers, generated recordings, run logs, stored reports, experiment scripts, vendored wheels and nested release artifacts.
- Generate test recordings in temporary directories from the source examples and small declarative integration inputs.
- Simplify the test harness and keep incompatible SDK compatibility profiles in separate environments.
- Replace historical navigation with current capture, inspection, integration and testing guidance, plus matching Markdown and HTML architecture maps.

The public capture and inspection interfaces and SQLite schema version 6 remain unchanged.
