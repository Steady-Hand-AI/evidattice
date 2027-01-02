"""Installed foundation checks: construction, turns, immutable receipts and scope."""
from collections import UserDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import FrozenInstanceError, replace
from importlib import metadata, resources
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import tomllib
from types import MappingProxyType
from typing import TypedDict

import pytest
from packaging.requirements import Requirement
from pytest_check import check

from evidattice import Recorder, RecorderError, inspect


COVERAGE = {'producers': {'model': 'test.model', 'host': 'test.host', 'mcp': 'test.mcp'},
            'model_complete': True}
ROOT = Path(__file__).resolve().parents[1]


def test_installed_foundation_turn_prompt_conditions_and_schema(tmp_path):
    path = tmp_path / 'recording.sqlite'
    prompt = {'question': 'What was submitted?', 'values': [True, 1, None]}
    conditions = {'z': 2, 'case': 'foundation'}
    rec = Recorder(path, capture='content', coverage=COVERAGE, environment={'synthetic': True})
    initial = rec.health()
    with rec.turn(prompt, conversation_id='conversation', conditions=conditions) as turn:
        assert turn.receipt.status == 'accepted', 'A valid turn must be admitted before its prompt can be inspected'
        check.is_none(turn.receipt.event_id, msg='Turn entry is a row transition, not a timeline event')
        check.equal(rec.capture_scope().turn_id, turn.receipt.turn_id, msg='Task-local scope must identify its admitted turn')
    check.is_none(turn.exit_receipt.event_id, msg='Turn exit also must not invent a timeline event')
    check.is_none(rec.capture_scope().turn_id, msg='Exiting a turn restores the previously unscoped caller')
    closed = rec.close()
    assert closed.writer_stopped and closed.portable, 'Foundation recording must join its writer and reopen as a portable file'
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as reader:
        row = reader.execute('SELECT t.*, a.body_text FROM turns t JOIN artifacts a ON t.prompt_ref=a.artifact_id').fetchone()
        assert row is not None, 'The public turn API must persist its original prompt and turn row'
        columns = [item[0] for item in reader.execute('SELECT * FROM turns').description]
        turn_row = dict(zip(columns, row[:-1]))
        run = reader.execute('SELECT environment_json,policy_json,coverage_json,close_state,dropped_events,writer_errors FROM runs').fetchone()
        assert run is not None, 'The installed writer must create exactly its recording run'
        check.equal(reader.execute("SELECT count(*) FROM sqlite_schema WHERE type='table'").fetchone()[0], 7,
                    msg='Installed capture must preserve the canonical seven-table contract')
        check.equal(reader.execute('PRAGMA user_version').fetchone()[0], 6,
                    msg='The installed resource must retain schema contract version 6')
        check.equal(reader.execute('SELECT count(*) FROM findings').fetchone()[0], 0,
                    msg='A recorder captures evidence without writing evaluation findings')
        check.equal(reader.execute('SELECT count(*) FROM events').fetchone()[0], 0,
                    msg='A no-tool turn must not acquire synthetic timeline observations')
        check.equal(json.loads(row[-1]), prompt, msg='The stored prompt must preserve exposed JSON types and values')
        check.equal(turn_row['condition_key'], hashlib.sha256(json.dumps(conditions, sort_keys=True, ensure_ascii=False,
                    separators=(',', ':'), allow_nan=False).encode()).hexdigest(),
                    msg='Condition identity must follow the independently specified sorted UTF-8 encoding')
        check.equal(turn_row['capture_state'], 'complete', msg='An ended loss-free no-work turn becomes complete only on close')
        check.equal(turn_row['host_outcome'], 'returned', msg='Normal lexical exit must record returned host outcome')
        check.equal(json.loads(run[0]), {'synthetic': True}, msg='Environment must remain the explicitly supplied metadata')
        check.equal(json.loads(run[2]), COVERAGE, msg='Run coverage must preserve fixed producer groups and declared model completeness')
        check.equal(run[3:], ('clean', 0, 0), msg='Loss-free foundation closure must have no dropped events or writer errors')
    check.equal(initial.state, 'accepting', msg='Constructor returns only after the accepting writer initialized successfully')
    health = rec.health()
    check.equal((health.state, health.ordinary.used_slots, health.ordinary.used_bytes,
                 health.completion.used_slots, health.completion.used_bytes), ('stopped', 0, 0, 0, 0),
                msg='Orderly drained close releases both capacity pools while preserving stopped admission')


@pytest.mark.parametrize(('fields', 'expected'), [
    ({}, (None, None)),
    ({'dataset_item_id': None, 'repeat_index': None}, (None, None)),
    ({'dataset_item_id': 'entrée-雪'}, ('entrée-雪', None)),
    ({'repeat_index': 0}, (None, 0)),
    ({'dataset_item_id': 'fixture-2', 'repeat_index': 2**63 - 1}, ('fixture-2', 2**63 - 1)),
], ids=['omitted', 'null', 'unicode-item', 'zero-repeat', 'both-with-max-repeat'])
def test_turn_writes_optional_dataset_fields(tmp_path, fields, expected):
    path = tmp_path / 'dataset.sqlite'
    rec = Recorder(path, capture='metadata', coverage=COVERAGE)
    try:
        with rec.turn('prompt', **fields) as turn:
            assert turn.receipt.status == 'accepted'
    finally:
        closed = rec.close()
    assert closed.portable
    identifiers = (rec.capture_scope().run_id, turn.receipt.turn_id)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        row, = db.execute('SELECT run_id, turn_id, dataset_item_id, repeat_index FROM turns')
    result = inspect.explain(path, *identifiers)
    assert result['ok'] is True
    observed = result['data']['turn']
    assert row[:2] == (observed['run_id'], observed['turn_id']) == identifiers
    for pair in (row[2:], (observed['dataset_item_id'], observed['repeat_index'])):
        assert pair == expected
        assert tuple(map(type, pair)) == tuple(map(type, expected))


@pytest.mark.parametrize('fields', [
    {'dataset_item_id': 19},
    {'dataset_item_id': '\ud800'},
    {'dataset_item_id': 'é' * 129},
    {'repeat_index': True},
    {'repeat_index': -1},
    {'repeat_index': '1'},
    {'repeat_index': 2**63},
], ids=['nonstring-item', 'unencodable-item', 'oversized-item', 'boolean-repeat',
        'negative-repeat', 'noninteger-repeat', 'unrepresentable-repeat'])
def test_invalid_dataset_fields_reject_before_admission(tmp_path, fields):
    path = tmp_path / 'invalid-dataset.sqlite'
    rec = Recorder(path, capture='metadata', coverage=COVERAGE)
    try:
        with rec.turn('invalid', **fields) as invalid:
            assert (invalid.receipt.status, invalid.receipt.reason, invalid.receipt.turn_id) == (
                'rejected', 'invalid_input', None)
        with rec.turn('neighbor', dataset_item_id='valid', repeat_index=0) as valid:
            assert valid.receipt.status == 'accepted'
    finally:
        closed = rec.close()
    assert closed.portable
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT turn_id, dataset_item_id, repeat_index FROM turns').fetchall() == [
            (valid.receipt.turn_id, 'valid', 0)]


def test_plain_json_turn_and_rejected_inner_json_scope(tmp_path):
    path = tmp_path / 'json-scope.sqlite'
    labels = {'group': 'fixture'}
    messages = ['one', 'two']
    prompt = {'messages': messages, 'labels': labels}
    rec = Recorder(path, capture='content', coverage=COVERAGE)
    try:
        with rec.turn(prompt, conditions=labels) as outer:
            assert outer.receipt.status == 'accepted'
            for value in (UserDict(labels), {'messages': [object()]}):
                with rec.turn(value) as rejected:
                    assert (rejected.receipt.status, rejected.receipt.reason, rejected.scope.turn_id) == (
                        'rejected', 'invalid_input', None)
                    event = rec.observe('model.request', scope=rec.capture_scope(), payload={'messages': []})
                    assert (event.status, event.reason) == ('rejected', 'invalid_scope')
                assert rec.capture_scope() == outer.scope
            event = rec.observe('cache.served', scope=outer.scope, facts={'owner': 'host'})
            assert event.status == 'accepted'
    finally:
        closed = rec.close()
    assert closed.portable
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        turn_id, body = db.execute(
            'SELECT turns.turn_id, body_text FROM turns JOIN artifacts ON prompt_ref = artifact_id'
        ).fetchone()
        assert json.loads(body) == prompt
        assert db.execute('SELECT turn_id, kind FROM events').fetchall() == [(turn_id, 'cache.served')]


def test_metadata_rejection_keeps_writer_scope_and_ticket_usable(tmp_path):
    path = tmp_path / 'metadata.sqlite'
    for coverage in (MappingProxyType(COVERAGE), {'producers': {**COVERAGE['producers'], 'host': object()}}):
        with pytest.raises(ValueError):
            Recorder(path, capture='metadata', coverage=coverage)
        assert not path.exists()

    rec = Recorder(path, capture='metadata', coverage=COVERAGE, limits=MappingProxyType({'ordinary_items': 16}))
    try:
        assert rec.health().ordinary.max_slots == 16
        with rec.turn('metadata') as turn:
            for facts in (UserDict({'owner': 'host'}), {'owner': 'host', 'ttl_ms': object()}):
                receipt = rec.observe('cache.served', scope=turn.scope, facts=facts)
                assert (receipt.status, receipt.reason, receipt.event_id) == ('rejected', 'invalid_input', None)
            observed = rec.observe('cache.served', scope=turn.scope, facts={'owner': 'host', 'ttl_ms': 4})
            assert observed.status == 'accepted'
            request = rec.observe('model.request', scope=turn.scope, payload={'messages': []})
            response = rec.observe('model.response', scope=turn.scope, payload={'content': 'response'}, facts={
                'model_call_id': request.model_call_id, 'usage': {'prompt_tokens': 4, 'cached_tokens': object()},
            })
            assert response.status == 'accepted'

            started = rec.start_operation(scope=turn.scope, client_id='peer', method='tools/call', arguments={})
            assert started.status == 'accepted' and started.ticket is not None
            error = {'origin': 'peer', 'type': 'failure', 'code': -32001}
            for invalid in (MappingProxyType(error), {**error, 'code': object()}):
                receipt = rec.finish_operation(started.ticket, status='protocol_error', error=invalid)
                assert (receipt.status, receipt.reason, receipt.event_id) == ('rejected', 'invalid_input', None)
            completed = rec.finish_operation(started.ticket, status='protocol_error', error=error)
            assert completed.status == 'accepted'
    finally:
        closed = rec.close()
    assert closed.portable
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute("SELECT event_id FROM events WHERE kind = 'cache.served'").fetchall() == [
            (observed.event_id,)]
        usage, = db.execute('SELECT details_json FROM events WHERE event_id = ?', (response.event_id,)).fetchone()
        assert json.loads(usage)['usage'] == {'prompt_tokens': 4, 'cached_tokens': None, 'cache_write_tokens': None}
        assert db.execute('SELECT operation_id, status, error_code FROM operations').fetchall() == [
            (started.operation_id, 'protocol_error', -32001)]
        terminal, = db.execute("SELECT details_json FROM events WHERE kind = 'mcp.response'").fetchone()
        assert json.loads(terminal)['error'] == error


def test_application_typed_dict_prompts_persist_directly_and_in_lists(tmp_path):
    class Sample(TypedDict):
        label: str
        count: int

    path = tmp_path / 'application-json.sqlite'
    sample: Sample = {'label': 'fixture', 'count': 3}
    samples: list[Sample] = [sample]
    rec = Recorder(path, capture='content', coverage=COVERAGE)
    try:
        with rec.turn(sample) as single:
            assert single.receipt.status == 'accepted'
        with rec.turn(samples) as group:
            assert group.receipt.status == 'accepted'
    finally:
        closed = rec.close()
    assert closed.portable
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        bodies = {turn_id: json.loads(body) for turn_id, body in db.execute(
            'SELECT turns.turn_id, body_text FROM turns JOIN artifacts ON prompt_ref = artifact_id'
        )}
    assert bodies == {single.receipt.turn_id: sample, group.receipt.turn_id: samples}
    assert type(bodies[single.receipt.turn_id]['count']) is int
    assert type(bodies[group.receipt.turn_id][0]['count']) is int


@pytest.mark.parametrize('suffix', ['', '-wal', '-shm', '-journal'], ids=['main', 'wal', 'shm', 'journal'])
def test_existing_file_or_sidecar_is_never_overwritten(tmp_path, suffix):
    path = tmp_path / 'existing.sqlite'
    existing = Path(str(path) + suffix)
    existing.write_bytes(b'owner evidence')
    # Existing destinations are an explicit public refusal, not recorder initialization failure.
    with pytest.raises(FileExistsError):
        Recorder(path, capture='content', coverage=COVERAGE)
    check.equal(existing.read_bytes(), b'owner evidence', msg='Refusing an existing path must preserve its exact original bytes')
    if suffix:
        check.is_false(path.exists(), msg='A preexisting sidecar must be refused before a new main database is created')


@pytest.mark.parametrize('overrides', [
    {'capture': 'guess'},
    {'comparisons': 1},
    {'limits': {'ordinary_items': 0}},
    {'limits': {'unknown': 1}},
    {'coverage': {'producers': {'model': 'm', 'host': 'h'}}},
    {'coverage': {'producers': {'model': None, 'host': 'h', 'mcp': 'c'}, 'model_complete': True}},
    {'coverage': {'producers': {'model': '', 'host': 'h', 'mcp': 'c'}}},
], ids=[
    'capture',
    'comparison-type',
    'zero-limit',
    'unknown-limit',
    'missing-producer',
    'contradictory-coverage',
    'empty-producer',
])
def test_invalid_configuration_fails_before_file_creation(tmp_path, overrides):
    path = tmp_path / 'invalid.sqlite'
    settings = {'capture': 'content', 'coverage': COVERAGE, **overrides}
    # Constructor configuration errors are intentionally hard ValueError prerequisites.
    with pytest.raises(ValueError):
        Recorder(path, **settings)
    check.is_false(path.exists(), msg='Invalid constructor input must not create an apparent recording')


def test_missing_parent_and_storage_initialization_error_are_distinct(tmp_path, monkeypatch):
    # A missing parent is invalid configuration; the recorder must not create directories implicitly.
    with pytest.raises(ValueError):
        Recorder(tmp_path / 'absent' / 'recording.sqlite', capture='content', coverage=COVERAGE)
    from evidattice import _storage
    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError('controlled initialization failure')
    monkeypatch.setattr(_storage, 'connect', unavailable)
    # A valid new path with unavailable SQLite storage must export RecorderError to the caller.
    with pytest.raises(RecorderError):
        Recorder(tmp_path / 'unavailable.sqlite', capture='content', coverage=COVERAGE)


def test_receipts_and_scopes_are_immutable_and_cross_recorder_scope_rejects(tmp_path):
    rec = Recorder(tmp_path / 'one.sqlite', capture='content', coverage=COVERAGE)
    other = Recorder(tmp_path / 'two.sqlite', capture='content', coverage=COVERAGE)
    try:
        with rec.turn('first') as turn:
            # A frozen receipt must not allow a caller to rewrite admission history.
            with pytest.raises(FrozenInstanceError):
                turn.receipt.status = 'rejected'
            # A frozen scope must not allow accidental attribution mutation.
            with pytest.raises(FrozenInstanceError):
                turn.scope.turn_id = 'invented'
            wrong = other.observe('cache.served', scope=turn.scope, facts={'owner': 'host'})
            forged = replace(turn.scope, turn_id='invented')
            changed = rec.observe('cache.served', scope=forged, facts={'owner': 'host'})
            check.equal((wrong.status, wrong.reason), ('rejected', 'invalid_scope'),
                        msg='A scope issued by another recorder must not cross the run boundary')
            check.equal((changed.status, changed.reason), ('rejected', 'invalid_scope'),
                        msg='A copied scope with altered identity must not become a caller-constructed attribution')
            # Health mappings must be immutable snapshots, not references to live counters.
            with pytest.raises(TypeError):
                rec.health().reason_counts['closed'] = 50
    finally:
        rec.close()
        other.close()


def test_schema_resource_matches_canonical_and_runtime_has_no_dependencies():
    installed = resources.files('evidattice').joinpath('schema.sql').read_bytes()
    check.equal(installed, (ROOT / 'src/evidattice/schema.sql').read_bytes(),
                msg='The wheel resource must be a byte-identical build copy of the single canonical schema')
    expected_version = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))['project']['version']
    check.equal(metadata.version('evidattice'), expected_version, msg='The installed package matches the source release version')
    requirements = [Requirement(value) for value in metadata.requires('evidattice') or []]
    base = [str(value) for value in requirements if value.marker is None or value.marker.evaluate({'extra': ''})]
    check.equal(base, [],
                msg='Recorder runtime must remain stdlib-only; SDK dependencies activate only with their optional extra')


@pytest.mark.parametrize('timeout', [
    0,
    10**400,
],
                         ids=[
    'zero',
    'unrepresentable',
])
def test_timeout_configuration_errors_preserve_accepting_state(tmp_path, timeout):
    rec = Recorder(tmp_path / 'timeout.sqlite', capture='metadata', coverage=COVERAGE)
    try:
        # Invalid close/finalize waits must be configuration errors, not an accidental shutdown.
        with pytest.raises(ValueError):
            rec.close(timeout)
        with pytest.raises(ValueError):
            rec.finalize(timeout)
        check.equal(rec.health().state, 'accepting', msg='Invalid wait configuration must leave the recorder available for a valid close')
    finally:
        rec.close()


def test_large_finite_timeout_remains_a_valid_bounded_platform_wait(tmp_path):
    rec = Recorder(tmp_path / 'large-timeout.sqlite', capture='metadata', coverage=COVERAGE)
    closed = rec.close(1e300)
    repeated = rec.finalize(1e300)
    check.is_true(closed.writer_stopped, msg='A finite positive timeout must not overflow the platform thread-join limit')
    check.is_true(closed.portable, msg='A large caller budget must still finish real SQLite finalization and fresh read')
    check.equal(repeated, closed, msg='An already portable recording must support a repeated finite-budget finalize')


@pytest.mark.parametrize('field', [
    'link-basis',
    'terminal-resolution',
])
def test_nonstring_enum_inputs_reject_without_running_host_comparisons(tmp_path, field):
    class HostObject:
        def __eq__(self, other):
            raise AssertionError('Capture validation must not execute an unsupported host value')

    rec = Recorder(tmp_path / 'invalid-enum.sqlite', capture='metadata', coverage=COVERAGE)
    try:
        scope = rec.capture_scope()
        value = HostObject()
        if field == 'dispatch-action':
            with rec.dispatch(action=value, name='tool', arguments={}) as dispatch:
                rejected = dispatch.receipt
        elif field == 'link-basis':
            rejected = rec.start_operation(scope=scope, client_id='client', method='tools/call',
                                           arguments={}, link_basis=value)
        else:
            started = rec.start_operation(scope=scope, client_id='client', method='tools/call', arguments={})
            assert started.status == 'accepted', 'The malformed terminal control requires an admitted operation'
            kwargs = {'status': 'ok', 'resolution': 'remote'}
            kwargs['status' if field == 'terminal-status' else 'resolution'] = value
            rejected = rec.finish_operation(started.ticket, **kwargs)
            finished = rec.finish_operation(started.ticket, status='ok', resolution='remote')
            check.equal(finished.status, 'accepted', msg='Rejecting invalid terminal metadata must preserve its usable completion ticket')
        check.equal((rejected.status, rejected.reason), ('rejected', 'invalid_input'),
                    msg='Unsupported enum values must return an invalid-input receipt instead of invoking host comparison code')
        check.equal(rec.health().state, 'accepting', msg='Expected producer validation must not disable further recording')
        check.equal(rec.health().writer_errors, 0, msg='Invalid producer metadata is not a storage failure')
    finally:
        rec.close()


@pytest.mark.parametrize('bad_mode', [
    'truncate',
    '',
    1,
    None,
    True,
], ids=['unknown-value', 'empty-value', 'int-type', 'none-type', 'bool-type'])
def test_invalid_mode_fails_before_file_creation(tmp_path, bad_mode):
    path = tmp_path / 'bad-mode.sqlite'
    with pytest.raises(ValueError):
        Recorder(path, capture='content', coverage=COVERAGE, mode=bad_mode)
    assert not path.exists()


def test_multi_run_sequential_and_concurrent_append_and_exclusive(tmp_path):
    path = tmp_path / 'multi.sqlite'
    run_ids = []
    for index in range(3):
        rec = Recorder(path, capture='content', coverage=COVERAGE)
        with rec.turn(f'seq-{index}') as turn:
            assert turn.receipt.status == 'accepted'
            assert rec.observe('cache.served', scope=turn.scope, facts={'owner': 'host'}).status == 'accepted'
        closed = rec.close()
        assert closed.writer_stopped and closed.portable and closed.run_close_state == 'clean'
        run_ids.append(rec.capture_scope().run_id)
    assert list(tmp_path.iterdir()) == [path]

    # Two overlapping concurrent writers on the initialized DB.
    first = Recorder(path, capture='content', coverage=COVERAGE, limits={'busy_timeout_ms': 100})
    second = Recorder(path, capture='content', coverage=COVERAGE, limits={'busy_timeout_ms': 100})
    try:
        with first.turn('concurrent-1') as t1, second.turn('concurrent-2') as t2:
            assert t1.receipt.status == 'accepted' and t2.receipt.status == 'accepted'
            assert first.observe('cache.served', scope=t1.scope, facts={'owner': 'host'}).status == 'accepted'
            assert second.observe('cache.served', scope=t2.scope, facts={'owner': 'host'}).status == 'accepted'
        run_ids.extend((first.capture_scope().run_id, second.capture_scope().run_id))
        first_close = first.close(timeout=2)
        assert first_close.writer_stopped and first_close.run_close_state == 'clean'
        assert not first_close.portable and first_close.reason == 'busy'
        assert first.health().writer_errors == 0
        # Remaining writer continues and transitions WAL -> DELETE on sole close.
        assert second.observe('cache.served', scope=second.capture_scope(), facts={'owner': 'host'}).status == 'accepted'
        second_close = second.close(timeout=2)
        assert second_close.writer_stopped and second_close.portable and second_close.run_close_state == 'clean'
        assert first.finalize(timeout=2).portable
    finally:
        first.close()
        second.close()

    # Two writers opening simultaneously on the initialized DB.
    barrier = threading.Barrier(2)

    def concurrent_worker(label):
        barrier.wait(timeout=5)
        rec = Recorder(path, capture='content', coverage=COVERAGE)
        try:
            with rec.turn(label) as turn:
                assert turn.receipt.status == 'accepted'
            rid = rec.capture_scope().run_id
        finally:
            closed = rec.close(timeout=5)
        return rid, closed

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [future.result(timeout=10) for future in (
            pool.submit(concurrent_worker, 'race-a'),
            pool.submit(concurrent_worker, 'race-b'),
        )]
    run_ids.extend(rid for rid, _ in results)
    assert all(closed.writer_stopped and closed.run_close_state == 'clean' for _, closed in results)
    assert any(closed.portable for _, closed in results)
    assert list(tmp_path.iterdir()) == [path]

    before_exclusive = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(FileExistsError):
        Recorder(path, capture='content', coverage=COVERAGE, mode='exclusive')
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before_exclusive
    assert list(tmp_path.iterdir()) == [path]

    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('PRAGMA journal_mode').fetchone() == ('delete',)
        assert db.execute('PRAGMA application_id').fetchone() == (0,)
        assert db.execute('PRAGMA user_version').fetchone() == (6,)
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        stored_runs = db.execute('SELECT run_id, close_state FROM runs').fetchall()
        assert {row[0] for row in stored_runs} == set(run_ids)
        assert len(stored_runs) == 7
        assert all(row[1] == 'clean' for row in stored_runs)


def test_in_place_overwrite_preserves_inode_and_refuses_locked_target(tmp_path):
    path = tmp_path / 'overwrite.sqlite'
    first = Recorder(path, capture='content', coverage=COVERAGE)
    with first.turn('initial') as turn:
        scope = turn.scope
        req = first.observe('model.request', scope=scope, payload={'messages': []})
        dec = first.observe('model.tool_call', scope=scope, payload={'arguments': {'x': 1}},
                            facts={'name': 'lookup', 'model_call_id': req.model_call_id})
        with first.dispatch(action='execute', name='lookup', arguments={'x': 1},
                            decision_event_ids=[dec.event_id]) as disp:
            started = first.start_operation(scope=disp.scope, client_id='c1', method='tools/call',
                                            name='lookup', arguments={'x': 1}, link_basis='host_hook')
            assert first.finish_operation(started.ticket, status='ok', result={'ok': True}).status == 'accepted'
        assert first.observe('model.response', scope=scope, payload={'content': 'done'},
                             facts={'model_call_id': req.model_call_id}).status == 'accepted'
    first_run = first.capture_scope().run_id
    assert first.close().portable
    # Seed a finding row so overwrite clears every one of the 7 canonical tables.
    with closing(sqlite3.connect(path)) as db:
        db.execute('PRAGMA foreign_keys = ON')
        db.execute("""INSERT INTO findings
            (finding_id, run_id, turn_id, analysis_id, checker, checker_version,
             config_json, config_hash, metric, result, evidence_ids_json, created_at)
            VALUES ('f1', ?, ?, 'a1', 'chk', '1', '{}', 'h1', 'm1', 'pass', '[]', 'now')""",
            (first_run, turn.receipt.turn_id))
        db.commit()
    original_inode = (path.stat().st_dev, path.stat().st_ino)

    # A locked DB must be refused without losing prior rows.
    locker = sqlite3.connect(path, isolation_level=None)
    try:
        locker.execute('BEGIN EXCLUSIVE')
        with pytest.raises(RecorderError):
            Recorder(path, capture='content', coverage=COVERAGE, mode='overwrite',
                     limits={'busy_timeout_ms': 40})
    finally:
        locker.execute('ROLLBACK')
        locker.close()
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT run_id FROM runs').fetchall() == [(first_run,)]

    second = Recorder(path, capture='content', coverage=COVERAGE, mode='overwrite')
    with second.turn('replacement') as replacement_turn:
        assert replacement_turn.receipt.status == 'accepted'
    second_run = second.capture_scope().run_id
    closed = second.close()
    assert closed.writer_stopped and closed.portable and closed.run_close_state == 'clean'
    assert (path.stat().st_dev, path.stat().st_ino) == original_inode
    assert list(tmp_path.iterdir()) == [path]
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('PRAGMA journal_mode').fetchone() == ('delete',)
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert db.execute('SELECT run_id FROM runs').fetchall() == [(second_run,)]
        for table in ('links', 'operations', 'findings', 'events'):
            assert db.execute(f'SELECT count(*) FROM {table}').fetchone() == (0,)
        assert db.execute('SELECT count(*) FROM turns').fetchone() == (1,)


def test_foreign_targets_refused_byte_identically_in_both_orders(tmp_path):
    def sha256(target):
        return hashlib.sha256(target.read_bytes()).hexdigest()

    def sidecars(target):
        return [s for s in ('-wal', '-shm', '-journal') if Path(str(target) + s).exists()]

    valid_seed = tmp_path / 'seed.sqlite'
    seed = Recorder(valid_seed, capture='content', coverage=COVERAGE)
    assert seed.close().portable

    text_file = tmp_path / 'notes.sqlite'
    text_file.write_bytes(b'ordinary text payload ' * 10)
    empty_file = tmp_path / 'empty.sqlite'
    empty_file.write_bytes(b'')
    corrupt_file = tmp_path / 'corrupt.sqlite'
    corrupt_file.write_bytes(b'SQLite format 3\x00' + b'\xff' * 120)
    third_party = tmp_path / 'third_party.sqlite'
    with closing(sqlite3.connect(third_party)) as db:
        db.execute('CREATE TABLE items(id INTEGER PRIMARY KEY, label TEXT)')
        db.execute("INSERT INTO items VALUES (1, 'keep')")
        db.commit()
    schema7 = tmp_path / 'schema7.sqlite'
    with closing(sqlite3.connect(schema7)) as db:
        db.execute('PRAGMA application_id = 0x46524248')
        db.execute('PRAGMA user_version = 7')
        db.execute('CREATE TABLE runs(run_id TEXT PRIMARY KEY)')
        db.commit()
    symlink_to_valid = tmp_path / 'link_valid.sqlite'
    symlink_to_valid.symlink_to(valid_seed)
    dangling_symlink = tmp_path / 'link_dangling.sqlite'
    dangling_symlink.symlink_to(tmp_path / 'nonexistent.sqlite')

    regular_foreign = [text_file, empty_file, corrupt_file, third_party, schema7]
    digests = {target: sha256(target) for target in [*regular_foreign, valid_seed]}

    def assert_refused():
        for target in (*regular_foreign, symlink_to_valid, dangling_symlink):
            for mode in ('append', 'overwrite'):
                with pytest.raises(FileExistsError):
                    Recorder(target, capture='content', coverage=COVERAGE, mode=mode)
                assert sidecars(target) == []
        for target, expected in digests.items():
            assert sha256(target) == expected
            assert sidecars(target) == []
        assert symlink_to_valid.is_symlink() and dangling_symlink.is_symlink()

    # Order A: valid create -> append -> foreign refusal -> append.
    db_a = tmp_path / 'order_a.sqlite'
    for _ in range(2):
        rec = Recorder(db_a, capture='content', coverage=COVERAGE)
        assert rec.close().portable
    assert_refused()
    rec = Recorder(db_a, capture='content', coverage=COVERAGE)
    assert rec.close().portable
    with closing(sqlite3.connect(db_a.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT count(*) FROM runs').fetchone() == (3,)

    # Order B: foreign refusal -> valid create -> append -> overwrite -> foreign recheck.
    assert_refused()
    db_b = tmp_path / 'order_b.sqlite'
    for _ in range(2):
        rec = Recorder(db_b, capture='content', coverage=COVERAGE)
        assert rec.close().portable
    inode_b = (db_b.stat().st_dev, db_b.stat().st_ino)
    rec = Recorder(db_b, capture='content', coverage=COVERAGE, mode='overwrite')
    assert rec.close().portable
    assert (db_b.stat().st_dev, db_b.stat().st_ino) == inode_b
    with closing(sqlite3.connect(db_b.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT count(*) FROM runs').fetchone() == (1,)
    assert_refused()


def test_recorder_exposes_path_run_id_and_resolves_directories(tmp_path):
    import os

    dir_path = tmp_path / 'recordings'
    rec1 = Recorder(str(dir_path) + os.sep, capture='content', coverage=COVERAGE)
    expected = (dir_path / 'evidattice.sqlite').absolute()
    assert rec1.path == expected
    assert isinstance(rec1.run_id, str) and rec1.run_id == rec1.capture_scope().run_id
    assert dir_path.is_dir() and dir_path.stat().st_mode & 0o777 == 0o700
    assert rec1.close().portable
    # Post-close run_id remains accessible and unchanged.
    assert rec1.run_id == rec1.capture_scope().run_id

    # Existing directory without trailing separator appends into <dir>/evidattice.sqlite.
    rec2 = Recorder(dir_path, capture='content', coverage=COVERAGE)
    assert rec2.path == expected
    assert rec2.run_id != rec1.run_id
    assert rec2.close().portable
    assert list(dir_path.iterdir()) == [dir_path / 'evidattice.sqlite']
    with closing(sqlite3.connect(expected.as_uri() + '?mode=ro', uri=True)) as db:
        assert {r[0] for r in db.execute('SELECT run_id FROM runs').fetchall()} == {rec1.run_id, rec2.run_id}

    # Symlink directory and missing ancestor leaf are refused cleanly.
    link_dir = tmp_path / 'link_dir'
    link_dir.symlink_to(dir_path)
    for bad in (link_dir, str(link_dir) + os.sep):
        with pytest.raises(FileExistsError):
            Recorder(bad, capture='content', coverage=COVERAGE)
    missing_leaf = tmp_path / 'missing_parent' / 'leaf'
    with pytest.raises(FileNotFoundError):
        Recorder(str(missing_leaf) + os.sep, capture='content', coverage=COVERAGE)
    assert not (tmp_path / 'missing_parent').exists()


def test_overwrite_refuses_active_wal_and_orphan_sidecars_without_modifying_live_db(tmp_path):
    path = tmp_path / 'live.sqlite'
    live = Recorder(path, capture='content', coverage=COVERAGE)
    try:
        with live.turn('active-turn') as turn:
            assert turn.receipt.status == 'accepted'
            assert live.observe('cache.served', scope=turn.scope, facts={'owner': 'host'}).status == 'accepted'
        live_run = live.run_id
        with pytest.raises(FileExistsError):
            Recorder(path, capture='content', coverage=COVERAGE, mode='overwrite')
        assert live.observe('cache.served', scope=live.capture_scope(), facts={'owner': 'host'}).status == 'accepted'
    finally:
        closed = live.close()
    assert closed.writer_stopped and closed.portable and closed.run_close_state == 'clean'
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT run_id FROM runs').fetchall() == [(live_run,)]
        assert db.execute('SELECT count(*) FROM events').fetchone() == (2,)

    original_digest = hashlib.sha256(path.read_bytes()).hexdigest()
    original_inode = (path.stat().st_dev, path.stat().st_ino)
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = Path(str(path) + suffix)
        sidecar.write_bytes(b'orphan-sidecar')
        try:
            with pytest.raises(FileExistsError):
                Recorder(path, capture='content', coverage=COVERAGE, mode='overwrite')
            assert hashlib.sha256(path.read_bytes()).hexdigest() == original_digest
            assert sidecar.read_bytes() == b'orphan-sidecar'
        finally:
            sidecar.unlink()

    replacement = Recorder(path, capture='content', coverage=COVERAGE, mode='overwrite')
    replacement_run = replacement.run_id
    assert replacement.close().portable
    assert (path.stat().st_dev, path.stat().st_ino) == original_inode
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT run_id FROM runs').fetchall() == [(replacement_run,)]


def test_model_response_noncomplete_state_forces_details_complete_false(tmp_path):
    path = tmp_path / 'response-states.sqlite'
    rec = Recorder(path, capture='content', coverage=COVERAGE)
    recorded = []
    try:
        for state in ('complete', 'partial', 'error', 'cancelled'):
            with rec.turn(f'turn-{state}') as turn:
                req = rec.observe('model.request', scope=turn.scope, payload={'messages': []})
                resp = rec.observe('model.response', scope=turn.scope, payload={'state': state},
                                   facts={'model_call_id': req.model_call_id, 'state': state, 'complete': True})
                assert resp.status == 'accepted'
                recorded.append((state, turn.receipt.turn_id, req.model_call_id, resp.event_id))
    finally:
        assert rec.close().portable

    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        for state, turn_id, model_call_id, event_id in recorded:
            row = db.execute('SELECT state, details_json FROM events WHERE event_id = ?', (event_id,)).fetchone()
            assert row[0] == state
            details = json.loads(row[1])
            expected_complete = state == 'complete'
            assert details['complete'] is expected_complete
            explained = inspect.explain(path, rec.run_id, turn_id)
            assert explained['ok'] is True
            call = next(item for item in explained['data']['calls'] if item['model_call_id'] == model_call_id)
            assert call['complete'] is expected_complete


def test_writer_transaction_mixed_rejection_and_commit_failure_does_not_double_release(tmp_path, monkeypatch):
    from evidattice._types import LogicalRejection

    path = tmp_path / 'mixed-tx.sqlite'
    rec = Recorder(path, capture='content', coverage=COVERAGE, limits={'batch_items': 6, 'batch_delay_ms': 10000})
    original_persist = rec._persist_bundle

    def mixed_persist(connection, bundle):
        if bundle.kind == 'turn.end':
            raise LogicalRejection('turn_update_lost')
        if bundle.kind == 'model.request':
            raise LogicalRejection('prerequisite_lost')
        return original_persist(connection, bundle)

    def failing_commit(connection):
        raise sqlite3.OperationalError('forced outer commit failure')

    monkeypatch.setattr(rec, '_persist_bundle', mixed_persist)
    monkeypatch.setattr(rec, '_commit_batch', failing_commit)
    with rec.turn('mixed') as turn:
        assert turn.receipt.status == 'accepted'
        assert rec.observe('cache.served', scope=turn.scope, facts={'owner': 'host'}).status == 'accepted'
    assert rec.observe('model.request', scope=rec.capture_scope(), payload={'messages': []}).status == 'accepted'
    assert rec.observe('cache.served', scope=rec.capture_scope(), facts={'owner': 'host'}).status == 'accepted'

    closed = rec.close(timeout=5)
    assert closed.writer_stopped and closed.run_close_state == 'incomplete'
    health = rec.health()
    assert health.state == 'failed'
    assert health.writer_errors == 1
    assert (health.ordinary.used_slots, health.ordinary.used_bytes,
            health.completion.used_slots, health.completion.used_bytes) == (0, 0, 0, 0)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT count(*) FROM events').fetchone() == (0,)


def test_resolve_recording_path_rejects_empty_and_overwrites_idle_persistent_wal(tmp_path):
    from evidattice._storage import resolve_recording_path

    with pytest.raises(ValueError, match='path must name a new local recording'):
        resolve_recording_path('')
    with pytest.raises(ValueError, match='path must name a new local recording'):
        Recorder('', capture='content', coverage=COVERAGE)

    # Create a canonical schema-6 DB and leave it cleanly closed with persistent WAL header (0x02 0x02) and 0 sidecars.
    path = tmp_path / 'persistent-wal.sqlite'
    first = Recorder(path, capture='content', coverage=COVERAGE)
    with first.turn('before') as turn:
        assert turn.receipt.status == 'accepted'
    assert first.close().portable

    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        assert conn.execute('PRAGMA journal_mode = WAL').fetchone()[0].lower() == 'wal'
    assert not any(Path(str(path) + suffix).exists() for suffix in ('-wal', '-shm', '-journal'))
    with path.open('rb') as handle:
        header = handle.read(20)
    assert header[18:20] == b'\x02\x02'
    original_inode = (path.stat().st_dev, path.stat().st_ino)

    replacement = Recorder(path, capture='content', coverage=COVERAGE, mode='overwrite')
    replacement_run = replacement.run_id
    with replacement.turn('after') as turn:
        assert turn.receipt.status == 'accepted'
    closed = replacement.close()
    assert closed.writer_stopped and closed.portable and closed.run_close_state == 'clean'
    assert (path.stat().st_dev, path.stat().st_ino) == original_inode
    assert list(tmp_path.iterdir()) == [path]
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('PRAGMA journal_mode').fetchone() == ('delete',)
        assert db.execute('SELECT run_id FROM runs').fetchall() == [(replacement_run,)]
        assert db.execute('SELECT count(*) FROM turns').fetchone() == (1,)


def test_turn_and_dispatch_retention_preserves_args_digest(tmp_path):
    path = tmp_path / 'turn-dispatch-retention.sqlite'
    rec = Recorder(path, capture='content', coverage=COVERAGE)
    try:
        with rec.turn(
            'SECRET_PROMPT_OMIT',
            conversation_id='c1',
            retention={'policy_id': 'omit', 'omitted_reason': 'host_policy'},
        ) as turn:
            assert turn.receipt.status == 'accepted'
            req = rec.observe('model.request', scope=turn.scope, payload={'messages': []})
            dec = rec.observe(
                'model.tool_call',
                scope=turn.scope,
                payload={'arguments': {'token': 'SECRET_ARG_OMIT'}},
                facts={'name': 'lookup', 'model_call_id': req.model_call_id},
            )
            with rec.dispatch(
                action='local',
                name='lookup',
                arguments={'token': 'SECRET_ARG_OMIT'},
                decision_event_ids=[dec.event_id],
                retention={'policy_id': 'omit', 'omitted_reason': 'host_policy'},
            ) as disp:
                assert disp.receipt.status == 'accepted'
            rec.observe(
                'model.response',
                scope=turn.scope,
                payload={'ok': True},
                facts={'model_call_id': req.model_call_id},
            )

        with rec.turn(
            'SECRET_PROMPT_REDACT',
            conversation_id='c2',
            retention={'policy_id': 'redact', 'retained': '[REDACTED_PROMPT]', 'redacted': True},
        ) as turn2:
            assert turn2.receipt.status == 'accepted'
            with rec.dispatch(
                action='refuse',
                name='rm',
                arguments={'target': 'SECRET_ARG_REDACT'},
                retention={'policy_id': 'redact', 'retained': {'arguments': '[REDACTED_ARG]'}, 'redacted': True},
            ) as disp2:
                assert disp2.receipt.status == 'accepted'

        # Invalid retention rejects cleanly without poisoning a valid neighbor.
        with rec.turn('bad', retention={'policy_id': 'broken'}) as bad_turn:
            assert (bad_turn.receipt.status, bad_turn.receipt.reason) == ('rejected', 'invalid_input')
        with rec.turn('valid-neighbor') as neighbor:
            assert neighbor.receipt.status == 'accepted'
            with rec.dispatch(action='local', name='ok', arguments={}, retention={'policy_id': 'broken'}) as bad_disp:
                assert (bad_disp.receipt.status, bad_disp.receipt.reason) == ('rejected', 'invalid_input')
    finally:
        assert rec.close().portable

    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        artifacts = {r['artifact_id']: dict(r) for r in db.execute('SELECT * FROM artifacts')}
        turns = [dict(r) for r in db.execute('SELECT * FROM turns ORDER BY started_at, turn_id')]
        events = [dict(r) for r in db.execute('SELECT * FROM events ORDER BY sequence')]

    t1_art = artifacts[turns[0]['prompt_ref']]
    assert t1_art['body_text'] is None and t1_art['omitted_reason'] == 'host_policy'
    t2_art = artifacts[turns[1]['prompt_ref']]
    assert json.loads(t2_art['body_text']) == '[REDACTED_PROMPT]' and t2_art['redacted'] == 1

    dec_event = next(e for e in events if e['kind'] == 'model.tool_call')
    disp_events = [e for e in events if e['kind'] == 'host.dispatch']
    assert len(disp_events) == 2
    d1_art = artifacts[disp_events[0]['payload_ref']]
    assert d1_art['body_text'] is None and d1_art['omitted_reason'] == 'host_policy'
    assert json.loads(disp_events[0]['details_json'])['args_digest'] == json.loads(dec_event['details_json'])['args_digest']
    d2_art = artifacts[disp_events[1]['payload_ref']]
    assert json.loads(d2_art['body_text']) == {'arguments': '[REDACTED_ARG]'} and d2_art['redacted'] == 1
    assert 'SECRET_PROMPT_OMIT' not in json.dumps(list(artifacts.values()))
    assert 'SECRET_PROMPT_REDACT' not in json.dumps(list(artifacts.values()))
    assert 'SECRET_ARG_REDACT' not in json.dumps(list(artifacts.values()))
