#!/usr/bin/env bash
# Exercise public source (working tree by default, or --committed HEAD) and installed distributions in a fresh directory.
set -euo pipefail

committed=${EVIDATTICE_CI_COMMITTED:-0}
profile=""
for arg in "$@"; do
    case "$arg" in
        core|integration)
            if [[ -n "$profile" ]]; then
                echo 'Usage: bash tools/ci.sh [--committed] core|integration' >&2; exit 2
            fi
            profile="$arg"
            ;;
        --committed) committed=1 ;;
        *) echo 'Usage: bash tools/ci.sh [--committed] core|integration' >&2; exit 2 ;;
    esac
done
if [[ -z "$profile" ]]; then
    echo 'Usage: bash tools/ci.sh [--committed] core|integration' >&2; exit 2
fi
unset PYTHONPATH PYTHONHOME PYTHONOPTIMIZE PYTEST_ADDOPTS PYTEST_DISABLE_PLUGIN_AUTOLOAD
export PYTHONDONTWRITEBYTECODE=1
python=$(command -v "${EVIDATTICE_PYTHON:-python3}")
repo=$(git rev-parse --show-toplevel)
work=$(mktemp -d "${EVIDATTICE_CI_PARENT:-${RUNNER_TEMP:-/tmp}}/evidattice-ci-XXXXXX")
trap 'rm -rf "$work"' EXIT
"$python" -I -B - "$repo" "$work" <<'PYTHON'
from pathlib import Path
import sys
assert not Path(sys.argv[2]).resolve().is_relative_to(Path(sys.argv[1]).resolve()), "Working directory must be outside the checkout"
PYTHON
chmod 0711 "$work"
umask 022
export TMPDIR="$work"
source_dir="$work/source"
mkdir "$source_dir"
if [[ "$committed" == 1 ]]; then
    git -C "$repo" archive --format=tar HEAD | tar -xf - -C "$source_dir"
    printf 'Committed source: %s\nWorking directory: %s\n' "$(git -C "$repo" rev-parse HEAD)" "$work"
else
    git -C "$repo" ls-files -z --cached --others --exclude-standard | "$python" -I -B -c '
from pathlib import Path
import os, shutil, sys

repo, dest = Path(sys.argv[1]), Path(sys.argv[2])
seen = set()
for entry in sys.stdin.buffer.read().split(b"\0"):
    if not entry:
        continue
    rel = os.fsdecode(entry)
    if rel in seen:
        continue
    seen.add(rel)
    src = repo / rel
    if not os.path.lexists(src):
        continue
    dst = dest / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst, follow_symlinks=False)
' "$repo" "$source_dir"
    printf 'Working tree source (base %s)\nWorking directory: %s\n' "$(git -C "$repo" rev-parse HEAD)" "$work"
fi
version=$("$python" -I -B - "$source_dir/pyproject.toml" <<'PYTHON'
from pathlib import Path
import sys
import tomllib

print(tomllib.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["project"]["version"])
PYTHON
)

"$python" -I -B - <<'PYTHON'
import sqlite3
import sys
assert sys.implementation.name == "cpython"
assert sys.version_info[:2] >= (3, 11)
assert sys.version_info.releaselevel == "final"
assert getattr(sys, "_is_gil_enabled", lambda: True)()
assert not sys.flags.optimize
print(sys.executable, sys.version, "SQLite", sqlite3.sqlite_version)
PYTHON

"$python" -I -B "$source_dir/tools/check_package.py" --source "$source_dir" --report "$work/source-report.json"
cp -R "$source_dir" "$work/build-source"
"$python" -I -B -m venv "$work/build-env"
build_python="$work/build-env/bin/python"
"$build_python" -I -B -m pip install build 'setuptools>=77.0.3' packaging
"$build_python" -I -B -m build --no-isolation --wheel --sdist --outdir "$work/dist" "$work/build-source"
wheel="$work/dist/evidattice-${version}-py3-none-any.whl"
sdist="$work/dist/evidattice-${version}.tar.gz"
"$python" -I -B "$source_dir/tools/check_package.py" --source "$source_dir" --wheel "$wheel" --sdist "$sdist" --report "$work/package-report.json"
EVIDATTICE_GUARD_SOURCE="$source_dir" EVIDATTICE_GUARD_WHEEL="$wheel" EVIDATTICE_GUARD_SDIST="$sdist" \
    "$python" -I -B "$source_dir/tools/test_package_guard.py"

"$python" -I -B -m venv "$work/test-env"
test_python="$work/test-env/bin/python"
"$test_python" -I -B -m pip install "$wheel"
requirements=(-r "$source_dir/requirements/test.txt")
if [[ "$profile" == integration ]]; then
    requirements+=(-r "$source_dir/requirements/integration.txt")
fi
"$test_python" -I -B -m pip install "${requirements[@]}"
"$test_python" -I -B -m pip check
"$test_python" -I -B -m pip freeze > "$work/resolved-dependencies.txt"
cat "$work/resolved-dependencies.txt"
cd "$work"
"$test_python" -I -B "$source_dir/tools/installed_smoke.py" --source "$source_dir" --output "$work/smoke" --profile "$profile"

cd "$source_dir"
pytest_recording_tests=(
    tests/test_pytest_attempts.py tests/test_pytest_distributed.py tests/test_pytest_inventory.py
    tests/test_pytest_propagation.py
)
if [[ "$profile" == core ]]; then
    tests=(
        tests/test_admission.py tests/test_async_shutdown.py tests/test_behavior.py tests/test_behavior_adapters.py
        tests/test_behavior_operations.py tests/test_behavior_query.py tests/test_bindings.py
        tests/test_capture_values.py tests/test_comparisons.py tests/test_contract.py
        tests/test_core.py tests/test_deferred.py tests/test_duplicate_transition.py
        tests/test_easy.py tests/test_lifecycle_ownership.py tests/test_inspection_diagnostics.py
        tests/test_failures.py tests/test_finalization.py tests/test_fixture.py
        tests/test_inspection_logging.py tests/test_inspection_query.py
        tests/test_inspection_snapshot.py tests/test_inspection_snapshot_api.py
        tests/test_inspection_gate.py tests/test_logging.py tests/test_proxy.py
        tests/test_scope_validation.py tests/test_shutdown.py tests/test_scale_regressions.py tests/test_testing.py
        tests/test_pytest_scope.py "${pytest_recording_tests[@]}"
        tests/test_agent_guide.py tests/test_easy_misuse_signals.py tests/test_cli_messages.py
        tests/test_docs_consistency.py
    )
else
    tests=(
        tests/test_integration_fixture.py tests/test_integration_history.py
        tests/test_tool_roundtrip.py tests/test_openai_mcp_example.py
        tests/test_easy_sdk.py tests/test_proxy_sdk.py
        tests/test_mcp_client.py tests/test_mcp_inspection.py tests/test_openai_chat.py
        tests/test_pytest_companion.py
        tests/test_inspection_checks.py tests/test_inspection_commands.py
        tests/test_inspection_content.py tests/test_inspection_inputs.py
        tests/test_inspection_navigation.py tests/test_inspection_slice.py
        tests/test_mcp_agent_metadata.py "${pytest_recording_tests[@]}"
    )
fi
"$test_python" -I -B -m pytest -n 4 -p no:cacheprovider --junitxml="$work/tests.xml" "${tests[@]}"

# Prove that the sdist alone rebuilds a byte-identical wheel matching source.
if [[ "$profile" == core ]]; then
    mkdir "$work/from-sdist"
    "$python" -I -B - "$sdist" "$work/from-sdist" <<'PYTHON'
import sys
import tarfile
with tarfile.open(sys.argv[1]) as archive:
    archive.extractall(sys.argv[2], filter="data")
PYTHON
    "$build_python" -I -B -m build --no-isolation --wheel --outdir "$work/rebuilt-dist" "$work/from-sdist/evidattice-${version}"
    rebuilt_wheel="$work/rebuilt-dist/evidattice-${version}-py3-none-any.whl"
    "$python" -I -B "$source_dir/tools/check_package.py" --source "$source_dir" --wheel "$rebuilt_wheel" --sdist "$sdist" --report "$work/rebuilt-report.json"
fi
