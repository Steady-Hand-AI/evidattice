"""Exercise the opt-in pytest integration through installed subprocesses."""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from textwrap import dedent

import pytest


_NATIVE_REPORT_PLUGIN = """
import json
import os
from pathlib import Path

_reports = []


def pytest_runtest_logreport(report):
    _reports.append([report.nodeid.split("[", 1)[0], report.when, report.outcome])


def pytest_sessionfinish(session, exitstatus):
    path = Path(os.environ["PYTEST_SCOPE_FIXTURE_REPORT"])
    path.write_text(json.dumps({"exit": int(exitstatus), "phases": _reports}), encoding="utf-8")
"""


_ORDINARY_SUITE = '''
import pytest


@pytest.fixture
def setup_error():
    raise RuntimeError("synthetic setup failure")


@pytest.fixture
def teardown_error():
    yield
    raise RuntimeError("synthetic teardown failure")


def test_passes():
    assert sum([2, 4]) == 6


def test_setup_error(setup_error):
    raise AssertionError("unreachable test body")


def test_call_error():
    assert 2 + 3 == 6, "synthetic assertion failure"


def test_skipped():
    pytest.skip("synthetic skip")


def test_teardown_error(teardown_error):
    assert True
'''


def _suite(directory, sources, conftest=""):
    directory.mkdir()
    for name, source in {**sources, "conftest.py": _NATIVE_REPORT_PLUGIN + dedent(conftest)}.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(source).lstrip("\n"), encoding="utf-8")


def _source_hashes(directory):
    return {str(path.relative_to(directory)): sha256(path.read_bytes()).hexdigest()
            for path in sorted(directory.rglob("*.py"))}


def _run_pytest(directory, name, *, build=None, options=()):
    report = directory / f"{name}.json"
    recording = directory / f"{name}.sqlite"
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_PLUGINS", None)
    env.update(
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYTEST_SCOPE_FIXTURE_REPORT=str(report),
        PYTEST_SCOPE_FIXTURE_ENABLED="1" if build is not None else "0",
    )
    command = [sys.executable, "-IB", "-m", "pytest", "-q", "-p", "no:cacheprovider", *options]
    if build is not None:
        command += ["-p", "evidattice.pytest_scope", "--evidattice-recording", str(recording),
                    "--evidattice-build", build]
    process = subprocess.run(command, cwd=directory, env=env, capture_output=True, text=True, timeout=30)
    (directory / f"{name}.native.log").write_text(
        f"Command: {command!r}\nExit: {process.returncode}\n"
        + process.stdout + process.stderr, encoding="utf-8",
    )
    assert report.is_file(), process.stdout + process.stderr
    reports = json.loads(report.read_text(encoding="utf-8"))
    assert reports["exit"] == process.returncode
    return process, reports, recording


@contextmanager
def _portable_read(path, destination):
    assert path.is_file()
    assert not list(path.parent.glob(path.name + "-*"))
    original = sha256(path.read_bytes()).hexdigest()
    destination.mkdir()
    copied = destination / path.name
    shutil.copyfile(path, copied)
    assert list(destination.iterdir()) == [copied]
    with closing(sqlite3.connect(copied.as_uri() + "?mode=ro&immutable=1", uri=True)) as reader:
        assert reader.execute("PRAGMA application_id").fetchone() == (0x46524248,)
        assert reader.execute("PRAGMA user_version").fetchone() == (7,)
        assert reader.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert reader.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert reader.execute("PRAGMA foreign_key_check").fetchall() == []
        yield reader
    assert sha256(path.read_bytes()).hexdigest() == original
    assert list(destination.iterdir()) == [copied]


def test_pytest_scope_plain_core_does_not_import_pytest(tmp_path):
    recording = tmp_path / "ordinary.sqlite"
    child = subprocess.run(
        [sys.executable, "-IB", "-c", """
import importlib.abc
import sys


class PytestUnavailable(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.partition(".")[0] in {"pytest", "_pytest", "pluggy"}:
            raise ModuleNotFoundError(fullname)
        return None


sys.meta_path.insert(0, PytestUnavailable())
from evidattice.behavior import BehaviorRecorder
with BehaviorRecorder(sys.argv[1]) as recorder:
    with recorder.scenario("plain-core") as execution:
        execution.measure("count", 3, value_type="int")
""", str(recording)], cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    assert child.returncode == 0, child.stdout + child.stderr
    with _portable_read(recording, tmp_path / "readback") as reader:
        assert reader.execute("SELECT value_int FROM measurements").fetchall() == [(3,)]


def test_pytest_scope_preserves_ordinary_native_phase_reports(tmp_path):
    directory = tmp_path / "ordinary"
    _suite(directory, {"test_native.py": _ORDINARY_SUITE})
    original = _source_hashes(directory)
    off, off_reports, off_recording = _run_pytest(directory, "capture-off")
    assert not list(directory.glob("*.sqlite*"))
    assert not off_recording.exists()
    on, on_reports, recording = _run_pytest(directory, "capture-on", build="fixture-build")
    assert off.returncode == on.returncode == 1
    assert off_reports == on_reports
    assert _source_hashes(directory) == original
    expected = [
        ("test_passes", (("setup", "passed"), ("call", "passed"), ("teardown", "passed"))),
        ("test_setup_error", (("setup", "failed"), ("teardown", "passed"))),
        ("test_call_error", (("setup", "passed"), ("call", "failed"), ("teardown", "passed"))),
        ("test_skipped", (("setup", "passed"), ("call", "skipped"), ("teardown", "passed"))),
        ("test_teardown_error", (("setup", "passed"), ("call", "passed"), ("teardown", "failed"))),
    ]
    expected_reports = [
        [f"test_native.py::{test_name}", when, outcome]
        for test_name, phases in expected for when, outcome in phases
    ]
    assert off_reports == {"exit": 1, "phases": expected_reports}
    with _portable_read(recording, tmp_path / "readback") as reader:
        assert reader.execute("SELECT build_id,close_state FROM runs").fetchall() == [("fixture-build", "clean")]
        assert _recorded_phase_reports(reader) == expected_reports


def test_pytest_scope_omits_raw_parameter_and_assertion_details(tmp_path):
    directory = tmp_path / "privacy"
    _suite(directory, {"test_privacy.py": '''
        import pytest

        @pytest.mark.parametrize("value", [pytest.param("fixture-value", id="raw parameter CANARY [policy]")])
        def test_private_report(value):
            local_only = "fixture-local-CANARY-5702"
            assert value == local_only, "fixture-assert-CANARY-2361"
    '''})
    original = _source_hashes(directory)
    off, off_reports, _ = _run_pytest(directory, "capture-off", options=("--showlocals",))
    assert not list(directory.glob("*.sqlite*"))
    on, on_reports, recording = _run_pytest(directory, "capture-on", build="fixture-build", options=("--showlocals",))
    assert off.returncode == on.returncode == 1
    assert off_reports == on_reports == {"exit": 1, "phases": [
        ["test_privacy.py::test_private_report", "setup", "passed"],
        ["test_privacy.py::test_private_report", "call", "failed"],
        ["test_privacy.py::test_private_report", "teardown", "passed"],
    ]}
    assert _source_hashes(directory) == original
    markers = ("raw parameter CANARY [policy]", "fixture-local-CANARY-5702", "fixture-assert-CANARY-2361")
    for marker in markers:
        assert marker in off.stdout and marker in on.stdout
        assert marker.encode() not in recording.read_bytes()
    with _portable_read(recording, tmp_path / "readback") as reader:
        recorded = _recorded_phase_reports(reader)
        assert [row[1:] for row in recorded] == [row[1:] for row in off_reports["phases"]]
        conditions, = reader.execute("SELECT conditions_json FROM scenario_executions").fetchone()
        assert json.loads(conditions)["parameter_mapping"] == "unmapped"
        assert reader.execute("SELECT count(*) FROM checks").fetchone() == (0,)
        assert reader.execute("SELECT count(*) FROM artifacts").fetchone() == (0,)


def _recorded_phase_reports(reader):
    rows = reader.execute(
        "SELECT s.scenario_id,e.kind,e.source_id,e.component,e.witness_class,json_extract(e.details_json,'$.phase') "
        "FROM events e JOIN scenario_executions s USING (run_id,execution_id) "
        "WHERE e.source_id='pytest' AND (e.kind LIKE 'pytest.setup.%' OR e.kind LIKE 'pytest.call.%' "
        "OR e.kind LIKE 'pytest.teardown.%') ORDER BY e.rowid"
    ).fetchall()
    reports = []
    for scenario, kind, source, component, witness, phase in rows:
        category, when, outcome = kind.split(".")
        assert (category, source, component, witness, phase) == ("pytest", "pytest", "pytest", "test_reported", when)
        reports.append([scenario, when, outcome])
    return reports


def test_pytest_scope_identity_and_parameter_aliases_across_builds(tmp_path):
    common = '''
        import pytest

        def test_inferred():
            assert 4 + 2 == 6

        @pytest.mark.evidattice(scenario="fixture.explicit", version="2")
        def test_explicit():
            assert True

        @pytest.mark.evidattice(params={"value": "approved-seat"})
        @pytest.mark.parametrize("value", [pytest.param(73, id="raw mapped fixture ID [private]")])
        def test_mapped(value):
            assert value == 73
    '''
    before_rename = '''
        def test_approved_before():
            assert 7 - 1 == 6

        def test_unapproved_before():
            assert 8 - 2 == 6
    '''
    after_rename = '''
        @pytest.mark.evidattice(rename_from="test_identity.py::test_approved_before")
        def test_approved_after():
            assert 7 - 1 == 6

        def test_unapproved_after():
            assert 8 - 2 == 6
    '''
    observed = []
    for index, renamed in enumerate((before_rename, after_rename)):
        directory = tmp_path / f"revision-{index}"
        _suite(directory, {"test_identity.py": dedent(common) + dedent(renamed)})
        original = _source_hashes(directory)
        build = f"build-{index}"
        process, _, recording = _run_pytest(directory, "active", build=build)
        assert process.returncode == 0, process.stdout + process.stderr
        assert _source_hashes(directory) == original
        assert b"raw mapped fixture ID [private]" not in recording.read_bytes()
        with _portable_read(recording, tmp_path / f"readback-{index}") as reader:
            assert reader.execute("SELECT build_id,close_state FROM runs").fetchall() == [(build, "clean")]
            rows = reader.execute(
                "SELECT scenario_id,scenario_version,execution_id,conditions_json FROM scenario_executions"
            ).fetchall()
            assert len(rows) == 5
            observed.append({scenario: (version, execution, json.loads(conditions))
                             for scenario, version, execution, conditions in rows})

    first, second = observed
    prefix = "test_identity.py::"
    stable = {prefix + name for name in ("test_inferred", "test_mapped", "test_approved_before")}
    stable.add("fixture.explicit")
    assert set(first) == stable | {prefix + "test_unapproved_before"}
    assert set(second) == stable | {prefix + "test_unapproved_after"}
    assert {item[1] for item in first.values()}.isdisjoint(item[1] for item in second.values())
    for key in stable:
        assert first[key][0] == second[key][0]
        assert first[key][2] == second[key][2]
        assert first[key][2]["scope"] == "test"
    assert first["fixture.explicit"][0] == "2"
    assert first[prefix + "test_inferred"][0] == "1"
    assert first[prefix + "test_mapped"][2]["parameters"] == {"value": "approved-seat"}


def _capture_identity_build(directory, build, module, cases):
    original = _source_hashes(directory)
    off, off_reports, _ = _run_pytest(directory, "capture-off")
    assert not list(directory.glob("*.sqlite*"))
    on, on_reports, recording = _run_pytest(directory, "capture-on", build=build)
    assert (off.returncode, on.returncode) == (0, 0), off.stdout + off.stderr + on.stdout + on.stderr
    assert off_reports == on_reports == {
        "exit": 0,
        "phases": [[f"{module}::{case}", phase, "passed"]
                   for case in cases for phase in ("setup", "call", "teardown")],
    }
    assert _source_hashes(directory) == original
    return recording


def test_pytest_scope_preserves_approved_versions_and_isolates_unusable_versions(tmp_path):
    module = "test_versions.py"
    source = '''
        import pytest

        @pytest.mark.evidattice(scenario="fixture.versioned")
        def test_default():
            pass

        @pytest.mark.evidattice(scenario="fixture.versioned", version="2.0.0+Stable.7")
        def test_stable():
            pass

        @pytest.mark.evidattice(scenario="fixture.versioned", version="BUILD_VERSION")
        def test_versioned():
            pass

        @pytest.mark.evidattice(scenario="fixture.versioned", version="password:pytest-version-canary-3091")
        def test_private():
            pass

        @pytest.mark.evidattice(scenario="fixture.versioned", version=None)
        def test_none():
            pass

        @pytest.mark.evidattice(scenario="fixture.versioned", version=7)
        def test_number():
            pass

        @pytest.mark.evidattice(scenario="fixture.versioned", version="")
        def test_empty():
            pass
    '''
    cases = ("test_default", "test_stable", "test_versioned", "test_private", "test_none", "test_number", "test_empty")
    comparable, unresolved = [], []
    for index, version in enumerate(("2.0.0+Build.RC.1", "2.0.0+Build.RC.2")):
        build = f"build-{index}"
        directory = tmp_path / build
        _suite(directory, {module: source.replace("BUILD_VERSION", version)})
        recording = _capture_identity_build(directory, build, module, cases)
        assert b"pytest-version-canary-3091" not in recording.read_bytes()

        with _portable_read(recording, tmp_path / f"readback-{index}") as reader:
            assert reader.execute("SELECT build_id,close_state FROM runs").fetchall() == [(build, "clean")]
            rows = reader.execute(
                "SELECT scenario_id,scenario_version,conditions_json FROM scenario_executions ORDER BY rowid"
            ).fetchall()
        assert 3 <= len(rows) <= len(cases)
        assert [row[:2] for row in rows[:3]] == [
            ("fixture.versioned", "1"), ("fixture.versioned", "2.0.0+Stable.7"), ("fixture.versioned", version),
        ]
        comparable.append(rows[:3])
        unresolved.append(set(rows[3:]))

    first, second = comparable
    assert first[:2] == second[:2]
    assert first[2] != second[2]
    assert unresolved[0].isdisjoint(unresolved[1])
    assert (unresolved[0] | unresolved[1]).isdisjoint(first + second)


def test_pytest_scope_keeps_token_assignment_versions_private(tmp_path):
    module = "test_token_versions.py"
    scenario = "fixture.token-version"
    approved = {
        "test_approved_lower": "3.0.0+token.1",
        "test_approved_mixed": "3.0.0+Token.2",
    }
    private = {
        "test_bare_colon": ("token:", "synthetic-version-canary-colon"),
        "test_bare_equals": ("token=", "synthetic-version-canary-equals"),
        "test_mixed_spaced": ("ToKeN : ", "synthetic-version-canary-mixed"),
        "test_upper_tabbed": ("TOKEN\t=\t", "synthetic-version-canary-tabbed"),
    }
    explicit = {**approved, **{case: prefix + value for case, (prefix, value) in private.items()}}
    source = f'''import pytest

@pytest.mark.evidattice(scenario={scenario!r})
def test_default():
    pass
'''
    for case, version in explicit.items():
        source += f'''
@pytest.mark.evidattice(scenario={scenario!r}, version={version!r})
def {case}():
    pass
'''
    cases = ("test_default", *explicit)
    expected = [(scenario, version) for version in ("1", *approved.values())]
    matching, local, leaks = [], [], {}
    for build in ("token-build-one", "token-build-two"):
        directory = tmp_path / build
        _suite(directory, {module: source})
        recording = _capture_identity_build(directory, build, module, cases)
        payload = recording.read_bytes()
        leaks[build] = [case for case, (_, value) in private.items() if value.encode() in payload]
        with _portable_read(recording, tmp_path / f"readback-{build}") as reader:
            assert reader.execute("SELECT build_id,close_state FROM runs").fetchall() == [(build, "clean")]
            rows = reader.execute(
                "SELECT scenario_id,scenario_version,conditions_json FROM scenario_executions ORDER BY rowid"
            ).fetchall()
        assert len(expected) <= len(rows) <= len(cases)
        approved_rows = rows[:len(expected)]
        assert [row[:2] for row in approved_rows] == expected
        assert all(json.loads(row[2]) == {"scope": "test", "parameters": {}} for row in approved_rows)
        matching.append(approved_rows)
        local.append(set(rows[len(expected):]))

    assert not any(leaks.values()), leaks
    assert matching[0] == matching[1]
    assert local[0].isdisjoint(local[1])
    assert (local[0] | local[1]).isdisjoint(matching[0])


def test_pytest_scope_combines_approved_parameter_axes_across_builds(tmp_path):
    module = "test_axes.py"
    source = '''
        import pytest

        @pytest.mark.parametrize("style", [
            pytest.param("RAW-VALUE-STYLE-A-WHITESPACE formal", id="RAW-ID-STYLE-A [private]",
                         marks=pytest.mark.evidattice(params={"style": "formal"})),
            pytest.param("RAW-VALUE-STYLE-B-WHITESPACE casual", id="RAW-ID-STYLE-B [private]",
                         marks=pytest.mark.evidattice(params={"style": "casual"})),
        ])
        @pytest.mark.parametrize("region", [
            pytest.param("RAW-VALUE-REGION-A-WHITESPACE north", id="RAW-ID-REGION-A [private]",
                         marks=pytest.mark.evidattice(params={"region": "north"})),
            pytest.param("RAW-VALUE-REGION-B-WHITESPACE south", id="RAW-ID-REGION-B [private]",
                         marks=pytest.mark.evidattice(params={"region": "south"})),
        ])
        def test_axes(style, region):
            assert style.endswith(("formal", "casual"))
            assert region.endswith(("north", "south"))

        @pytest.mark.parametrize("style", ["RAW-VALUE-INCOMPLETE-WHITESPACE casual"])
        @pytest.mark.parametrize("region", [
            pytest.param("RAW-VALUE-INCOMPLETE-WHITESPACE north",
                         marks=pytest.mark.evidattice(params={"region": "north"})),
        ])
        def test_incomplete(style, region):
            assert style.endswith("casual") and region.endswith("north")

        @pytest.mark.parametrize("style", [
            pytest.param("RAW-VALUE casual", marks=pytest.mark.evidattice(params={"style": "casual"})),
        ])
        @pytest.mark.parametrize("region", [
            pytest.param("RAW-VALUE north", marks=[
                pytest.mark.evidattice(params={"region": "north"}),
                pytest.mark.evidattice(params={"region": "south"}),
            ]),
        ])
        def test_overlapping(style, region):
            assert style.endswith("casual") and region.endswith("north")

        @pytest.mark.parametrize("style", [
            pytest.param("RAW-VALUE casual", marks=pytest.mark.evidattice(params={"style": "casual"})),
        ])
        @pytest.mark.parametrize("password", [
            pytest.param("RAW-VALUE synthetic", marks=pytest.mark.evidattice(params={"password": "private-axis-canary"})),
        ])
        def test_private_axis(style, password):
            assert style.endswith("casual") and password.endswith("synthetic")
    '''
    mapped, local_keys = [], []
    local_cases = ("test_incomplete", "test_overlapping", "test_private_axis")
    for index in range(2):
        build = f"build-{index}"
        directory = tmp_path / build
        build_source = source.replace("RAW-", f"RAW-BUILD-{index}-")
        _suite(directory, {module: build_source})
        recording = _capture_identity_build(directory, build, module, ("test_axes",) * 4 + local_cases)
        raw = recording.read_bytes()
        assert f"RAW-BUILD-{index}-".encode() not in raw
        assert b"private-axis-canary" not in raw

        with _portable_read(recording, tmp_path / f"readback-{index}") as reader:
            assert reader.execute("SELECT build_id,close_state FROM runs").fetchall() == [(build, "clean")]
            rows = reader.execute(
                "SELECT scenario_id,scenario_version,conditions_json FROM scenario_executions ORDER BY rowid"
            ).fetchall()
        assert [row[:2] for row in rows] == [
            (f"{module}::test_axes", "1"),
        ] * 4 + [(f"{module}::{case}", "1") for case in local_cases]
        conditions = [json.loads(row[2]) for row in rows]
        complete, incomplete = conditions[:4], conditions[4:]
        assert [entry["parameters"] for entry in complete] == [
            {"region": "north", "style": "formal"},
            {"region": "north", "style": "casual"},
            {"region": "south", "style": "formal"},
            {"region": "south", "style": "casual"},
        ]
        assert all("local_parameter_key" not in entry for entry in complete)
        for entry in incomplete:
            assert entry["parameter_mapping"] == "unmapped"
            assert entry["parameters"] == {}
            assert entry["local_parameter_key"]
        mapped.append(complete)
        keys = {entry["local_parameter_key"] for entry in incomplete}
        assert len(keys) == len(local_cases)
        local_keys.append(keys)

    assert mapped[0] == mapped[1]
    assert local_keys[0].isdisjoint(local_keys[1])


def test_pytest_scope_separates_shared_fixtures_and_function_phases(tmp_path):
    directory = tmp_path / "fixtures"
    _suite(directory, {"pkg/__init__.py": "", "pkg/test_scopes.py": '''
        class TestAdjacent:
            def test_first(self, per_test):
                assert per_test(11) == 11

            def test_second(self, per_test):
                assert per_test(22) == 22
    '''}, conftest='''
        import pytest

        def _measure(key, value):
            if os.environ["PYTEST_SCOPE_FIXTURE_ENABLED"] == "1":
                from evidattice.pytest_scope import current_scenario
                owner = current_scenario()
                assert owner is not None
                owner.measure(key, value, value_type="int")
            return value

        @pytest.fixture(scope="session", autouse=True)
        def shared_session(request):
            _measure("session-fixture", 10)
            request.addfinalizer(lambda: _measure("session-fixture", 12))
            yield
            _measure("session-fixture", 11)

        @pytest.fixture(scope="package", autouse=True)
        def shared_package():
            _measure("package-fixture", 10)
            yield
            _measure("package-fixture", 11)

        @pytest.fixture(scope="module", autouse=True)
        def shared_module():
            _measure("module-fixture", 10)
            yield
            _measure("module-fixture", 11)

        @pytest.fixture(scope="class", autouse=True)
        def shared_class():
            _measure("class-fixture", 10)
            yield
            _measure("class-fixture", 11)

        @pytest.fixture
        def per_test():
            _measure("per-test", 1)
            yield lambda value: _measure("per-test", value)
            _measure("per-test", 2)
    ''')
    original = _source_hashes(directory)
    off, off_reports, _ = _run_pytest(directory, "capture-off")
    on, on_reports, recording = _run_pytest(directory, "capture-on", build="fixture-build")
    assert off.returncode == on.returncode == 0, on.stdout + on.stderr
    assert off_reports == on_reports
    assert _source_hashes(directory) == original

    with _portable_read(recording, tmp_path / "readback") as reader:
        rows = reader.execute(
            "SELECT s.scenario_id,s.execution_id,s.conditions_json,d.metric_key,m.value_int,"
            "       json_extract(e.details_json,'$.phase') "
            "FROM measurements m JOIN metric_definitions d USING (definition_id) "
            "JOIN scenario_executions s USING (run_id,execution_id) "
            "JOIN events e ON (e.run_id,e.execution_id,e.event_id)=(m.run_id,m.execution_id,m.witness_event_id)"
        ).fetchall()
        by_scope = {}
        for scenario, execution, conditions, metric, value, phase in rows:
            state = by_scope.setdefault(scenario, (execution, json.loads(conditions), []))
            assert state[:2] == (execution, json.loads(conditions))
            state[2].append((metric, value, phase))
        assert len({value[0] for value in by_scope.values()}) == len(by_scope) == 6
        for name, value in (("test_first", 11), ("test_second", 22)):
            scenario = f"pkg/test_scopes.py::TestAdjacent::{name}"
            _, conditions, facts = by_scope[scenario]
            assert conditions["scope"] == "test"
            assert sorted(facts) == [
                ("per-test", 1, "setup"), ("per-test", 2, "teardown"), ("per-test", value, "call"),
            ]
        for scope in ("session", "package", "module", "class"):
            _, conditions, facts = by_scope[f"pytest.fixture::{scope}::shared_{scope}"]
            assert (conditions["scope"], conditions["fixture_scope"]) == ("fixture", scope)
            expected = [(f"{scope}-fixture", 10, "setup"), (f"{scope}-fixture", 11, "teardown")]
            if scope == "session":
                expected.append(("session-fixture", 12, "teardown"))
            assert sorted(facts) == expected


def test_pytest_scope_bound_token_restores_context_and_refuses_stale_use(tmp_path):
    directory = tmp_path / "tokens"
    _suite(directory, {"test_tokens.py": '''
        def test_first(bound_work):
            assert bound_work() == 7

        def test_second(bound_work):
            assert bound_work() == 7
    '''}, conftest='''
        from concurrent.futures import ThreadPoolExecutor
        import pytest

        first_token = None

        @pytest.fixture
        def bound_work(request):
            def work():
                global first_token
                if os.environ["PYTEST_SCOPE_FIXTURE_ENABLED"] != "1":
                    return 7
                from evidattice.pytest_scope import bind_scope, capture_scope, current_scenario
                owner = current_scenario()
                assert owner is not None
                if request.node.name == "test_first":
                    first_token = capture_scope()
                    assert first_token is not None

                    def worker():
                        assert current_scenario() is None
                        assert capture_scope() is None
                        with bind_scope(first_token):
                            assert current_scenario() is owner
                            current_scenario().measure("live-worker", 31, value_type="int")
                            with bind_scope(None):
                                assert current_scenario() is None
                            assert current_scenario() is owner
                        assert current_scenario() is None
                        assert capture_scope() is None

                    with ThreadPoolExecutor(max_workers=1) as pool:
                        pool.submit(worker).result(timeout=5)
                else:
                    assert first_token is not None
                    with bind_scope(first_token):
                        stale = current_scenario()
                        if stale is not None:
                            stale.measure("stale-worker", 999, value_type="int")
                        assert stale is None
                        assert capture_scope() is None
                    assert current_scenario() is owner
                    owner.measure("next-test", 73, value_type="int")
                return 7
            return work
    ''')
    original = _source_hashes(directory)
    off, off_reports, _ = _run_pytest(directory, "capture-off")
    on, on_reports, recording = _run_pytest(directory, "capture-on", build="fixture-build")
    assert off.returncode == on.returncode == 0, on.stdout + on.stderr
    assert off_reports == on_reports
    assert _source_hashes(directory) == original

    with _portable_read(recording, tmp_path / "readback") as reader:
        assert reader.execute(
            "SELECT s.scenario_id,d.metric_key,m.value_int,json_extract(e.details_json,'$.phase') "
            "FROM measurements m JOIN metric_definitions d USING (definition_id) "
            "JOIN scenario_executions s USING (run_id,execution_id) "
            "JOIN events e ON (e.run_id,e.execution_id,e.event_id)=(m.run_id,m.execution_id,m.witness_event_id) "
            "ORDER BY s.scenario_id"
        ).fetchall() == [
            ("test_tokens.py::test_first", "live-worker", 31, "call"),
            ("test_tokens.py::test_second", "next-test", 73, "call"),
        ]


def test_external_inventory_preserves_native_node_ids_without_pytest_config(tmp_path):
    from evidattice import pytest_scope

    directory = tmp_path / "suite"
    _suite(directory, {"test_external.py": '''
        import pytest

        @pytest.mark.evidattice(params={"number": "approved"})
        @pytest.mark.parametrize("number", [pytest.param(4, id="synthetic-native-id")])
        def test_original(number):
            assert number == 4
    '''}, '''
        def pytest_runtest_logreport(report):
            _reports.append([report.nodeid, report.when, report.outcome])
    ''')
    control = tmp_path / "control"
    control.mkdir()
    inventory = control / "required.json"
    scenario = "test_external.py::test_original"
    inventory.write_text(json.dumps({
        "schema": 1, "required": [{"scenario": scenario, "variant": {"number": "approved"}}],
    }), encoding="utf-8")
    original = _source_hashes(directory)

    off, native_off, off_recording = _run_pytest(directory, "off")
    on, native_on, recording = _run_pytest(
        directory, "on", build="synthetic-external-inventory",
        options=(f"--evidattice-inventory={inventory}",),
    )

    assert not off_recording.exists()
    assert off.returncode == on.returncode == 0
    assert native_off == native_on == {
        "exit": 0, "phases": [
            [f"{scenario}[synthetic-native-id]", phase, "passed"] for phase in ("setup", "call", "teardown")
        ],
    }
    assert _source_hashes(directory) == original
    final = recording.with_suffix(".sqlite.final.json")
    start = recording.with_suffix(".sqlite.start.json")
    result = pytest_scope.reconcile_manifests(start, final, inventory_path=inventory)
    requirement, = result["requirements"]
    assert (requirement["scenario"], requirement["status"]) == (scenario, "observed")
    assert b"synthetic-native-id" not in start.read_bytes() + final.read_bytes() + recording.read_bytes()
    with _portable_read(recording, tmp_path / "copied") as db:
        assert db.execute("SELECT scenario_id FROM scenario_executions").fetchall() == [(scenario,)]

    assert "--evidattice-inventory=required.json" in pytest_scope.__doc__
