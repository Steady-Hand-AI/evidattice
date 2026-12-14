# Testing

## Run the suites

```sh
bash tools/ci.sh core          # SDK-free suite
bash tools/ci.sh integration   # adds the OpenAI and MCP SDK tests
```

`tools/ci.sh` works on the committed `HEAD`, in a fresh directory outside the checkout:

1. Exports the source and checks it against `tools/public_files.txt` with `tools/check_package.py`.
2. Builds the wheel and the sdist, checks both, and runs `tools/test_package_guard.py`.
3. Installs the wheel into a new environment with `requirements/test.txt` (and `requirements/integration.txt` for `integration`).
4. Runs `tools/installed_smoke.py`, then `pytest -n 4` on the profile's module list. The lists are in the script.

| Variable | Effect |
|---|---|
| `EVIDATTICE_PYTHON` | Interpreter to use (default `python3`). Must be a final, GIL-enabled CPython 3.11 or newer. |
| `EVIDATTICE_CI_PARENT` | Parent of the working directory (default `/tmp`). |

Uncommitted changes are not tested. Hosted CI runs `core` on CPython 3.11 and 3.14 and `integration` on 3.14.

To iterate on one module, install the package and `requirements/test.txt` in a virtual environment and run `python -m pytest tests/test_core.py`.

## Compatibility profiles

Each profile needs its own new environment: install the built wheel, then only that profile's requirements file. MCP 1.x and MCP 2.x cannot share an environment. A missing SDK is neither a failed core test nor a passed compatibility test.

| Profile | Requirements | Tests |
|---|---|---|
| Native, any-llm | `requirements/native.txt` | `compatibility_tests/native` |
| Pydantic AI | `requirements/recipes.txt` | `compatibility_tests/recipes` |
| fast-agent | `requirements/fast-agent.txt` | `compatibility_tests/fast_agent` |
| FastMCP | `requirements/fastmcp.txt` | `compatibility_tests/fastmcp` |
| Legacy MCP 1.x | `requirements/legacy.txt` | `compatibility_tests/legacy` |

```sh
python -m pip install build && python -m build --wheel     # writes dist/
python -m venv legacy-env
legacy-env/bin/python -m pip install dist/evidattice-0.5.28-py3-none-any.whl -r requirements/legacy.txt
legacy-env/bin/python -m pytest -n 4 -p no:cacheprovider compatibility_tests/legacy
```

## What the tests use

- Recordings are created in temporary directories. No recorded database is shipped.
- `tests/producers/` holds the scenario producers; `tests/fixtures/integration/` holds the JSON inputs of the integration scenario.
- SDK tests use the real SDKs against deterministic local peers. Nothing contacts a network service.
- `tests/test_agent_guide.py` runs the first schema 7 and schema 6 recording examples and checks annotated CLI exit codes against the installed package. `tests/test_docs_consistency.py` checks the one-page diagram against the product.

## Package contents

`tools/public_files.txt` is the exact list of files in the source tree and the sdist. `tools/check_package.py --source DIR --wheel WHEEL --sdist SDIST` fails on any other file, including agent instruction files, plans, recordings and environment directories. Add a new file to the list in the same change.
