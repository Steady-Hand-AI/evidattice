# Releasing

**Version and tag `0.6.0` · Python 3.11+ · SQLite schema 6**

The [README](../README.md) pins installation and documentation links to `0.6.0`. For source checkouts, see the [agent guide](agent-guide.md).

The manual [publish workflow](../.github/workflows/publish.yml) builds one wheel/sdist candidate from `main`, verifies it, and promotes that exact pair through TestPyPI, PyPI, and GitHub Releases.

## Workflow inputs and CI gate

Run `.github/workflows/publish.yml` via `workflow_dispatch` from `main`:

| Input | Required value |
|---|---|
| `mode` | `validate-only` (default) or `staged-release` |
| `expected_commit` | Lowercase 40-character commit SHA on `main` |
| `release_version` | `0.6.0` |
| `planned_tag` | `0.6.0` (no `v` prefix) |

- `validate-only` builds, checks, and uploads the 4-file candidate Actions artifact without publishing or tagging.
- `staged-release` additionally requires an existing annotated `0.6.0` tag pointing to `expected_commit`, and rechecks `main`, tag, and candidate digests before every stage.
- Both modes require a passing **main push** run of CI workflow ID `403832745` (`.github/workflows/ci.yml`) from GitHub Actions app `15368` on `expected_commit` with all three jobs green: `core / Python 3.11`, `core / Python 3.14`, and `integration / Python 3.14`.

## Four-file candidate

The build exports clean tracked source, runs the package guard, strict Twine checks, installed core smoke, and an sdist-to-wheel rebuild parity check (normalized member names and bytes must match; archive timestamps may differ). It uploads one flat Actions artifact containing exactly four files:

| File | Purpose |
|---|---|
| `evidattice-0.6.0-py3-none-any.whl` | Installable wheel |
| `evidattice-0.6.0.tar.gz` | Source distribution |
| `manifest.json` | Commit, tree, workflow, version, tag, CI run/attempt, filenames, sizes, and SHA-256 digests |
| `SHA256SUMS` | Distribution checksums |

Downstream jobs download and verify this exact artifact without rebuilding.

## Environments and Trusted Publishers

Configure GitHub environments with `main`-only deployment rules (the workflow uses OIDC with `id-token: write` only on registry jobs and `contents: write` only on GitHub Release; no tokens or passwords are stored):

| GitHub environment | Approval | Role |
|---|---|---|
| `testpypi` | Required reviewer | TestPyPI Trusted Publishing |
| `pypi` | Required reviewer | PyPI Trusted Publishing |
| `github-release` | Automatic after PyPI | Create and publish GitHub Release |

Trusted Publisher settings:

| Setting | TestPyPI | PyPI |
|---|---|---|
| Project name | `evidattice` | `evidattice` |
| GitHub owner | `Steady-Hand-AI` | `Steady-Hand-AI` |
| Repository | `evidattice` | `evidattice` |
| Workflow filename | `publish.yml` | `publish.yml` |
| Environment | `testpypi` | `pypi` |

## Dispatch commands

Validate a candidate on `main`:

```sh
release_commit='<FULL_40_CHARACTER_REVIEWED_COMMIT>'
gh workflow run publish.yml --repo Steady-Hand-AI/evidattice --ref main \
    -f mode=validate-only -f expected_commit="$release_commit" \
    -f release_version=0.6.0 -f planned_tag=0.6.0
```

Run staged publication (inspect the artifact in [Actions](https://github.com/Steady-Hand-AI/evidattice/actions) before approving `testpypi` and `pypi`):

```sh
release_commit='<FULL_40_CHARACTER_REVIEWED_COMMIT>'
gh workflow run publish.yml --repo Steady-Hand-AI/evidattice --ref main \
    -f mode=staged-release -f expected_commit="$release_commit" \
    -f release_version=0.6.0 -f planned_tag=0.6.0
```

Stages run strictly in order:

1. **TestPyPI:** Upload missing approved files, verify downloaded bytes against `manifest.json`, and run installed core smoke on the downloaded wheel.
2. **PyPI:** After `pypi` approval, repeat upload, byte verification, and installed smoke on PyPI.
3. **GitHub Release:** Verify the tag, draft release using [release notes](release-notes.md) plus the four candidate assets, then publish and verify.

## Partial resume and conflicts

- **Safe resume:** A rerun may upload only missing registry files or release assets after confirming every already-present expected item is byte-identical to `manifest.json`.
- **Hard stop on conflict:** Unexpected filenames, mismatched bytes, a moved tag, or conflicting release metadata halt the run. Never delete or overwrite a registry release, move a tag, or replace published assets.

## Local release-helper tests

See the [testing guide](testing.md) for package and CI suites. Run the offline release-helper unit tests in a clean venv with [requirements/release.txt](../requirements/release.txt):

```sh
release_python=$(command -v "${EVIDATTICE_PYTHON:-python3}") || exit 1
release_work=$(mktemp -d /tmp/evidattice-release-XXXXXX)
"$release_python" -I -B -m venv "$release_work/env"
"$release_work/env/bin/python" -I -B -m pip install -r requirements/release.txt
TMPDIR="$release_work" "$release_work/env/bin/python" -I -B \
    -m unittest discover -s tools -p 'test_release*.py' -v
```

Set `EVIDATTICE_GUARD_SOURCE`, `EVIDATTICE_GUARD_WHEEL`, and `EVIDATTICE_GUARD_SDIST` (pointing outside the checkout) to run candidate-pair checks against locally built distributions.
