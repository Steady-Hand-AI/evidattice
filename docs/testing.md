# Testing

## Evidence assertions in tests

Use `assert_evidence` (lazily exported at top-level `from evidattice import assert_evidence, EvidenceReadError`, and also in `evidattice.testing`) to gate recordings inside `pytest` or `unittest`:

```python
from evidattice import AgentRecorder, EvidenceReadError, assert_evidence

with AgentRecorder("recordings/", strict=True) as rec:
    with rec.conversation("test") as conv:
        with conv.turn("What is 2 + 2?"):
            with conv.model_call({"messages": [{"role": "user", "content": "What is 2 + 2?"}]}) as call:
                call.done({"content": "4"})

result = assert_evidence(rec)
```

Signature: `assert_evidence(path="evidattice.sqlite", *, run=None, run_id=None, expect=None, min_activity=None, allow_local_tools=False)`.

- **First parameter `path`:** Accepts a recorder instance (`Recorder`, `AgentRecorder`, or `BehaviorRecorder`), a `.sqlite` file path, or a directory (selecting the newest `.sqlite` file).
- **Run-bound recorders and `run=` / `run_id=`:** Passing a recorder binds strictly to `(rec.path, rec.run_id)` using post-close `rec.run_id`, preventing false passes against older runs in append-mode recordings. Passing a disabled or unstarted recorder raises `EvidenceReadError` with `reason == "recording_disabled"`. Both `run=` and `run_id=` are accepted as keyword aliases (matching `evidattice.inspect.*`); passing conflicting `run=` and `run_id=` values, or an explicit `run=` / `run_id=` that conflicts with `rec.run_id`, raises `ValueError`.
- **Verdicts and errors:** PASS returns the `inspect.gate` dict; FAIL or UNKNOWN raises `AssertionError` with the formatted gate report; read, schema, timeout, or invalid configuration errors raise `EvidenceReadError`.
- **Decision-aware auto-profile:** Omitting `expect` and `min_activity` infers expectations from producers and decisions (`model_responses >= 1` for 0-decision Q&A; `decision_accountability` + `answer_occurrences >= 1` when non-refused/non-deferred decisions exist; `tool_calls >= 1` for proxy; `turns >= 1` for `BehaviorRecorder`/pytest). When every non-rerun completed host turn was skipped (`host_outcome == "skipped"`), host-only `gate` still passes (exit `0`), sets `data["all_turns_skipped"] = True`, and prints an explicit skipped-turns note in `gate --text`. `allow_local_tools=True` sets `--answers mcp`.
- Keep independent assertions on application outputs alongside `assert_evidence(rec)` ([Regression example](../examples/regression/test_host.py)).

## Pytest plugin and `evidattice_scenario` fixture

Evidattice registers a controller-only `pytest11` plugin (`evidattice.pytest_scope`) that remains inert unless `--evidattice-recording=PATH` is passed (accepting a `.sqlite` file or directory and appending runs by default). Under `pytest-xdist`, workers write zero SQLite files — staged events travel back to the single controller recorder via pytest's native `report.user_properties`.

When `--evidattice-recording=DIR/` is used, `pytest_configure` validates the target path upfront and the plugin buffers session reports until `pytest_sessionfinish`, avoiding SQLite lock contention and verdict shadowing with in-test `AgentRecorder` or `BehaviorRecorder` instances targeting the same directory. Standalone `BehaviorRecorder()` defaults to `"evidattice.sqlite"`, resolves directories to `<dir>/evidattice.sqlite`, accepts `path=None` or `enabled=False` as a zero-file no-op mode, and accepts optional `limits=` to override its buffered batch defaults.

Request the built-in `evidattice_scenario` fixture in any test to record schema 6 host observations alongside pytest's own phase events:

- `evidattice_scenario.operation(name, payload=MISSING)` / `observe_call(name, fn, *args, **kwargs)` — record timed `host.operation` events.
- `evidattice_scenario.measure(name, value=MISSING, *, unit=None, value_type=None, state="present", reason=None)` — record typed `host.measurement` facts (including canonical `Decimal` values).
- `evidattice_scenario.check(name, state="pass", *, reason=None, payload=MISSING)` — record `host.check` outcomes (`pass`, `fail`, `unknown`, `not_applicable`, `skip`).

Without `--evidattice-recording`, every `evidattice_scenario` method is a safe no-op. Inspect recorded `pytest` and `BehaviorRecorder` turns with `evidattice turns FILE --text`, `evidattice explain FILE --last --text`, or MCP `explain_turn` to surface `dataset_item`, `outcome`, and metadata-only `host_events` (`host.operation`, `host.measurement`, `host.check`). See [Recipe 7 in Agent setup](agent-setup.md#recipe-7-pytest-suite-with-evidattice_scenario-lane-4) for a runnable example.

## Run the CI suites

```sh
bash tools/ci.sh core          # SDK-free suite + mypy static type check
bash tools/ci.sh integration   # OpenAI and MCP SDK integration tests
```

`tools/ci.sh` builds from the live working tree by default (pass `--committed` or set `EVIDATTICE_CI_COMMITTED=1` for committed `HEAD`) inside a fresh temporary directory outside the checkout that is cleaned up automatically on exit:

1. Exports source and validates it with `tools/check_package.py`.
2. Builds the `0.6.0` wheel and sdist, verifies both with `tools/check_package.py`, and runs `tools/test_package_guard.py`.
3. Installs the wheel into a fresh venv with `requirements/test.txt` (plus `requirements/integration.txt` for `integration`).
4. Runs `tools/installed_smoke.py`.
5. In `core`, runs `python -m mypy src/evidattice` (must pass with 0 errors), then `pytest -n 4` over all core test modules, then rebuilds the wheel from the sdist alone and checks byte-for-byte parity via `tools/check_package.py`.

| Variable | Effect |
|---|---|
| `EVIDATTICE_PYTHON` | Interpreter to use (default `python3`; final, GIL-enabled CPython 3.11+). |
| `EVIDATTICE_CI_PARENT` | Parent directory for temporary CI work dirs (default `/tmp`). |
| `EVIDATTICE_CI_COMMITTED` | Set to `1` to export committed `HEAD` instead of the working tree. |

Hosted CI runs `core` on CPython 3.11 and 3.14 and `integration` on 3.14. To iterate on a single module locally, install the package and `requirements/test.txt` and run `python -I -B -m pytest tests/test_core.py`.

## Compatibility profiles

Each profile uses its own clean venv in a temporary directory outside the checkout (install the `0.6.0` wheel plus that profile's requirements file; MCP 1.x and MCP 2.x cannot share an environment):

| Profile | Requirements | Tests |
|---|---|---|
| Native, any-llm | `requirements/native.txt` | `compatibility_tests/native` |
| Pydantic AI | `requirements/recipes.txt` | `compatibility_tests/recipes` |
| fast-agent | `requirements/fast-agent.txt` | `compatibility_tests/fast_agent` |
| FastMCP | `requirements/fastmcp.txt` | `compatibility_tests/fastmcp` |
| Legacy MCP 1.x | `requirements/legacy.txt` | `compatibility_tests/legacy` |

```sh
work=$(mktemp -d)
python -m pip install build && python -m build --wheel --outdir "$work/dist"
python -m venv "$work/legacy-env"
"$work/legacy-env/bin/python" -m pip install "$work/dist/evidattice-0.6.0-py3-none-any.whl" -r requirements/legacy.txt
"$work/legacy-env/bin/python" -I -B -m pytest -n 4 -p no:cacheprovider compatibility_tests/legacy
```

## Documentation and package guards

- `tests/test_docs_consistency.py` validates `docs/architecture.html` static bounds and `data-*` product parity, `docs/inspection.md` signature parity, `llms.txt` and `docs/agent-setup.md` link/anchor/AST/JSON validity, 8-kind observation coverage in `docs/capture.md`, and 0.6.0 release doc consistency.
- `tests/test_agent_guide.py` executes the documented pytest, `BehaviorRecorder`, core `Recorder`, README, and flagship `docs/agent-setup.md` recipes and verifies every annotated `# exit N` CLI command against the installed wheel.
- `tools/check_package.py --source DIR --wheel WHEEL --sdist SDIST` enforces required root files, `sdist == source` inventory (including root `llms.txt` via `MANIFEST.in`), canonical `src/evidattice/schema.sql`, UTF-8 text, no symlinks, forbidden names/directories/suffixes, credential/personal-path patterns, metadata, entry points (`console_scripts`, `pytest11`), `SOURCES.txt`, and `RECORD` SHA-256 digests.
