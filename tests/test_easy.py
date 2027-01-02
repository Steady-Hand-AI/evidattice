"""SDK-free public host integration, bounded replay and explicit selection."""
import asyncio
from contextlib import closing
from copy import deepcopy
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from evidattice.easy import AgentRecorder, IntegrationError
from evidattice import MISSING
from evidattice._types import CaptureResult


def rows(path, table='events'):
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute('SELECT * FROM ' + table)]


def choice(conv, payload=None):
    with conv.model_call(payload or {'messages': []}) as call:
        native = {'content': 'host parses this'}
        assert call.done(native) is native
    return call.choice('echo', {'text': 'alpha'}, raw='host parses this')


def selected(conv, *, value='alpha', key=MISSING, prepared=False, message=None):
    """A real local invocation; no synthetic MCP operation is introduced."""
    selected_choice = choice(conv)
    with selected_choice.run(local=True) as attempt:
        assert attempt.call(lambda: value) == value
    message = {'role': 'tool', 'content': value} if message is None else message
    assert attempt.answer(message, key=key, prepared=prepared) is message
    return message, attempt


def replay(conv, messages, keys=None):
    with conv.model_call({'messages': messages}, message_keys=keys) as call:
        call.done({'content': 'ok'})


def test_inert_core_import_and_disabled_host(tmp_path):
    destination = tmp_path / 'inert.sqlite'
    _ = AgentRecorder(destination)
    assert not destination.exists()
    code = "import sys; from evidattice.easy import AgentRecorder; assert not any(x in sys.modules for x in ['openai','mcp','httpx2'])"
    assert subprocess.run([sys.executable, '-I', '-c', code], cwd=tmp_path).returncode == 0
    with AgentRecorder(None) as disabled:
        conv = disabled.conversation('chat')
        with conv.turn('one'):
            message, attempt = selected(conv)
            replay(conv, [message])
    with AgentRecorder(destination, enabled=False) as disabled_flag:
        assert disabled_flag.path is None
        conv2 = disabled_flag.conversation('chat')
        with conv2.turn('one'):
            message, attempt = selected(conv2)
            replay(conv2, [message])
    assert not destination.exists()
    assert conv.binding_count == conv.prepared_bytes == 0
    assert conv2.binding_count == conv2.prepared_bytes == 0
    assert disabled.finalize() is None and disabled_flag.finalize() is None


def test_conversation_turn_forwards_dataset_fields(tmp_path):
    path = tmp_path / 'conversation-dataset.sqlite'
    with AgentRecorder(path) as agent:
        with agent.conversation('chat') as conv:
            with conv.turn('prompt', dataset_item_id='entrée-雪', repeat_index=0):
                replay(conv, [])
    row, = rows(path, 'turns')
    assert (row['conversation_id'], row['dataset_item_id'], row['repeat_index']) == ('chat', 'entrée-雪', 0)
    assert type(row['repeat_index']) is int
    request, = [event for event in rows(path) if event['kind'] == 'model.request']
    assert (request['run_id'], request['turn_id']) == (row['run_id'], row['turn_id'])


@pytest.mark.parametrize('fields', [{'dataset_item_id': 19}, {'repeat_index': True}],
                         ids=['nonstring-item', 'boolean-repeat'])
def test_invalid_conversation_turn_leaves_only_valid_neighbor(tmp_path, fields):
    path = tmp_path / 'invalid-conversation-dataset.sqlite'
    with AgentRecorder(path) as agent:
        with agent.conversation('invalid') as conv:
            with conv.turn('invalid', **fields):
                pass
        with agent.conversation('neighbor') as conv:
            with conv.turn('valid', dataset_item_id='valid', repeat_index=0):
                pass
    row, = rows(path, 'turns')
    assert (row['conversation_id'], row['dataset_item_id'], row['repeat_index']) == ('neighbor', 'valid', 0)

def test_manual_local_native_identity_and_cross_turn_replay(tmp_path):
    path = tmp_path / 'local.sqlite'
    native = {'value': ['alpha']}
    with AgentRecorder(path, capture='content', all_model_calls_recorded=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            selected_choice = choice(conv)
            with selected_choice.run(local=True) as attempt:
                assert attempt.call(lambda: native) is native
            message = attempt.answer({'role': 'tool', 'content': 'alpha'})
        with conv.turn('two'):
            replay(conv, [message])
        assert conv.binding_count == 1
    events, links = rows(path), rows(path, 'links')
    assert rec.finalize().portable
    assert not [e for e in events if e['kind'].startswith('mcp.')]
    assert len([e for e in events if e['kind'] == 'host.tool_result']) == 1
    answers = [link for link in links if link['relation'] == 'answers']
    assert len(answers) == 1
    assert json.loads(answers[0]['details_json'])['result_event_id'] is None


def test_local_text_and_text_block_results_bind_comparable_result_event_id(tmp_path):
    path = tmp_path / 'local-text.sqlite'
    blocks = [{'type': 'text', 'text': 'part-1'}, {'type': 'text', 'text': 'part-2'}]

    async def async_blocks():
        return blocks

    with AgentRecorder(path, capture='content', all_model_calls_recorded=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            c1 = choice(conv)
            with c1.run(local=True) as a1:
                assert a1.call(lambda: 'hello') == 'hello'
            m1 = a1.answer({'role': 'tool', 'content': 'hello'})

            c2 = choice(conv)
            with c2.run(local=True) as a2:
                assert asyncio.run(a2.acall(async_blocks)) == blocks
            m2 = a2.answer({'role': 'tool', 'content': blocks})

            c3 = choice(conv)
            with c3.run(local=True) as a3:
                assert a3.call(lambda: {'non_text': 1}) == {'non_text': 1}
            m3 = a3.answer({'role': 'tool', 'content': 'summary'})

            replay(conv, [m1, m2, m3])

    events = rows(path)
    local_results = [e for e in events if e['kind'] == 'host.tool_result']
    assert len(local_results) == 3
    digests = [json.loads(e['details_json'])['result_text_digest']['value'] for e in local_results]
    assert digests[0] is not None and digests[1] is not None and digests[2] is None
    answer_links = sorted(
        (link for link in rows(path, 'links') if link['relation'] == 'answers'),
        key=lambda link: link['target_pointer'],
    )
    bound_ids = [json.loads(link['details_json'])['result_event_id'] for link in answer_links]
    assert bound_ids == [local_results[0]['event_id'], local_results[1]['event_id'], None]


@pytest.mark.parametrize('capture', ['content', 'metadata'])
def test_key_rebuilt_stripped_history_and_prepared_snapshot(tmp_path, capture):
    path = tmp_path / 'replay.sqlite'
    with AgentRecorder(path, capture=capture) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            message, _ = selected(conv, key='answer-1', prepared=True)
        with conv.turn('two'):
            rebuilt = deepcopy(message)
            rebuilt.pop('tool_call_id', None)
            replay(conv, [rebuilt], ['answer-1'])
            rebuilt['content'] = 'changed after binding'
            replay(conv, [rebuilt], ['answer-1'])
        assert conv.prepared_bytes > 0
        conv.close()
        assert conv.binding_count == conv.prepared_bytes == 0
    events, links = rows(path), rows(path, 'links')
    assert len([link for link in links if link['relation'] == 'answers']) == 2
    assert len([link for link in links if link['relation'] == 'inserted_into']) == 1
    requests = [json.loads(e['details_json']) for e in events if e['kind'] == 'model.request']
    assert any('insertion_destination_mismatch' in json.dumps(details) for details in requests)


def test_explicit_missing_key_never_falls_back_to_identity(tmp_path):
    path = tmp_path / 'missing.sqlite'
    with AgentRecorder(path, capture='content') as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            message, _ = selected(conv)
            replay(conv, [message], ['absent-key'])
    assert not [link for link in rows(path, 'links') if link['relation'] == 'answers']
    assert 'binding_key_missing' in json.dumps(rows(path))


def test_key_conflict_stays_unknown_and_never_overwrites(tmp_path):
    path = tmp_path / 'conflict.sqlite'
    with AgentRecorder(path, capture='content') as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            first, _ = selected(conv, key='answer')
            second, _ = selected(conv, key='answer')
            replay(conv, [first, second], ['answer', 'answer'])
        assert conv.binding_count == 1
        assert any(note['reason'] == 'binding_conflict' for note in rec.diagnostics)
    assert not [link for link in rows(path, 'links') if link['relation'] == 'answers']
    assert 'binding_conflict' in json.dumps(rows(path))


def test_overflow_overloaded_role_predicate_stays_unknown(tmp_path):
    path = tmp_path / 'overflow.sqlite'
    with AgentRecorder(path, capture='content', binding_limit=1) as rec:
        conv = rec.conversation('chat', is_tool_message=lambda msg: msg.get('source') == 'tool')
        with conv.turn('one'):
            first, _ = selected(conv, message={'role': 'system', 'content': 'one', 'source': 'tool'})
            second, _ = selected(conv, message={'role': 'system', 'content': 'two', 'source': 'tool'})
            replay(conv, [first, second])
        assert conv.binding_count == 1
        assert any(note['reason'] == 'binding_limit' for note in rec.diagnostics)
    assert len([link for link in rows(path, 'links') if link['relation'] == 'answers']) == 1
    assert 'binding_key_missing' in json.dumps(rows(path))


def test_generation_restart_and_new_conversation_never_borrow(tmp_path):
    rec = AgentRecorder(tmp_path / 'first.sqlite', capture='content').start()
    old = rec.conversation('same')
    with old.turn('one'):
        message, _ = selected(old, key='same')
    rec.close()
    assert old.binding_count == 0
    rec.start(tmp_path / 'second.sqlite')
    new = rec.conversation('same')
    with new.turn('two'):
        replay(new, [message], ['same'])
    rec.close()
    assert not [link for link in rows(tmp_path / 'second.sqlite', 'links') if link['relation'] == 'answers']
    assert 'binding_key_missing' in json.dumps(rows(tmp_path / 'second.sqlite'))


@pytest.mark.parametrize('existing', [False, True])
def test_directory_generations_append_into_one_file_and_configuration_stays_inert(tmp_path, existing):
    directory = tmp_path / 'recordings with spaces'
    if existing:
        directory.mkdir(mode=0o750)
    destination = directory if existing else str(directory) + '/'
    rec = AgentRecorder(destination, capture='content')
    assert directory.exists() is existing
    if existing:
        assert list(directory.iterdir()) == []
    paths = []
    for index in range(3):
        rec.start()
        path = Path(rec.path)
        assert path.is_absolute() and path == directory / 'evidattice.sqlite'
        assert path.is_file()
        conv = rec.conversation('generation')
        with conv.turn(str(index)):
            message, _ = selected(conv)
            replay(conv, [message])
        rec.close()
        assert conv.binding_count == 0
        paths.append(path)
    assert paths == [directory / 'evidattice.sqlite'] * 3
    assert list(directory.iterdir()) == [directory / 'evidattice.sqlite']
    recorded_runs = rows(paths[0], 'runs')
    assert len(recorded_runs) == 3
    assert len({run['run_id'] for run in recorded_runs}) == 3
    assert all(run['close_state'] == 'clean' for run in recorded_runs)
    assert directory.stat().st_mode & 0o777 == (0o750 if existing else 0o700)
    assert paths[0].stat().st_mode & 0o777 == 0o600
    replacement = tmp_path / 'explicit.sqlite'
    rec.start(replacement).close()
    assert Path(rec.path) == replacement
    rec.start().close()
    assert len(rows(replacement, 'runs')) == 2
    with pytest.raises(FileExistsError):
        AgentRecorder(replacement, mode='exclusive').start()
    rec.start(None).close()
    assert rec.path is None and list(directory.iterdir()) == [directory / 'evidattice.sqlite']


@pytest.mark.parametrize('alternate', [False, True], ids=['native', 'alternate-policy'])
def test_missing_directory_leaf_recognizes_supported_separators(tmp_path, monkeypatch, alternate):
    from evidattice import _storage

    separator = os.sep
    directory = tmp_path / 'missing leaf'
    with monkeypatch.context() as patch:
        if alternate:
            # Isolate suffix policy only; this is not a native Windows filesystem test.
            patch.setattr(_storage, 'os', SimpleNamespace(
                sep='\\', altsep='/', fspath=os.fspath, getpid=os.getpid))
            separator = '/'
        requested = str(directory) + separator
        selected_path = _storage.resolve_recording_path(requested)
        assert isinstance(selected_path, Path) and selected_path.is_absolute()
        assert selected_path == directory / 'evidattice.sqlite'
        assert directory.is_dir() and directory.stat().st_mode & 0o777 == 0o700
        assert not selected_path.exists() and list(directory.iterdir()) == []
        following = _storage.resolve_recording_path(requested)
        assert following == selected_path == directory / 'evidattice.sqlite'
        assert not following.exists()
    # The path helper has reserved nothing; only the actual writer creates the DB.
    with AgentRecorder(selected_path) as rec:
        assert rec.path is selected_path and selected_path.is_file()
    assert selected_path.stat().st_mode & 0o777 == 0o600
    assert rows(selected_path, 'runs')[0]['close_state'] == 'clean'
    assert list(directory.iterdir()) == [selected_path]


def test_directory_disabled_and_missing_ancestors_do_not_create_paths(tmp_path):
    destination = tmp_path / 'missing' / 'leaf'
    rec = AgentRecorder(str(destination) + '/')
    rec.start(None).close()
    assert not destination.parent.exists()
    with pytest.raises(FileNotFoundError):
        rec.start(str(destination) + '/')
    assert not destination.parent.exists()


@pytest.mark.parametrize('as_path', [False, True])
def test_explicit_relative_destination_preserves_caller_value_and_type(tmp_path, monkeypatch, as_path):
    monkeypatch.chdir(tmp_path)
    destination = Path('relative.sqlite') if as_path else 'relative.sqlite'
    rec = AgentRecorder(destination)
    assert rec.path is destination and not Path(destination).exists()
    rec.start()
    assert rec.path is destination and Path(destination).is_file()
    rec.close()
    rec.start()
    assert rec.path is destination and len(rows(Path(destination), 'runs')) == 2
    rec.close()
    with pytest.raises(FileExistsError):
        AgentRecorder(destination, mode='exclusive').start()
    assert rec.path is destination
    replacement = 'replacement.sqlite'
    rec.start(replacement).close()
    assert rec.path is replacement and Path(replacement).is_file()


def test_symlink_directory_and_invalid_mode_are_refused(tmp_path):
    real_dir = tmp_path / 'real'
    real_dir.mkdir()
    link_dir = tmp_path / 'link'
    link_dir.symlink_to(real_dir)
    for target in (link_dir, str(link_dir) + '/'):
        with pytest.raises(FileExistsError):
            AgentRecorder(target).start()
    assert list(real_dir.iterdir()) == []
    for bad_mode in ('invalid', 1, None, True):
        with pytest.raises(ValueError):
            AgentRecorder(tmp_path / 'never.sqlite', mode=bad_mode)
    assert not (tmp_path / 'never.sqlite').exists()


@pytest.mark.parametrize('destination', [17, b'bytes.sqlite'])
def test_invalid_destination_type_retains_value_error(tmp_path, monkeypatch, destination):
    monkeypatch.chdir(tmp_path)
    rec = AgentRecorder(destination)
    with pytest.raises(ValueError, match='path must name a new local recording'):
        rec.start()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('suffix', ['', '-wal', '-shm', '-journal'])
def test_facade_explicit_destination_conflicts_preserve_files(tmp_path, suffix):
    destination = tmp_path / 'reserved.sqlite'
    conflict = Path(str(destination) + suffix)
    conflict.write_bytes(b'preexisting bytes')
    with pytest.raises(FileExistsError):
        AgentRecorder(destination).start()
    assert conflict.read_bytes() == b'preexisting bytes'
    assert list(tmp_path.iterdir()) == [conflict]


def test_two_concurrent_conversations_keep_equal_keys_separate(tmp_path):
    path = tmp_path / 'concurrent.sqlite'
    async def host(rec):
        ready = asyncio.Event()
        entered = 0
        async def conversation(name):
            nonlocal entered
            conv = rec.conversation(name)
            with conv.turn(name):
                message, _ = selected(conv, value=name, key='same')
                entered += 1
                if entered == 2:
                    ready.set()
                await ready.wait()
                replay(conv, [deepcopy(message)], ['same'])
        await asyncio.gather(conversation('left'), conversation('right'))
    with AgentRecorder(path, capture='content') as rec:
        asyncio.run(host(rec))
    events = {event['event_id']: event for event in rows(path)}
    links = [link for link in rows(path, 'links') if link['relation'] == 'answers']
    assert len(links) == 2
    assert all(events[link['source_event_id']]['turn_id'] == events[link['target_event_id']]['turn_id'] for link in links)
    assert len({events[link['source_event_id']]['turn_id'] for link in links}) == 2


def test_overlapping_turn_cannot_borrow_outer_scope(tmp_path):
    path = tmp_path / 'overlap.sqlite'
    with AgentRecorder(path, capture='content') as rec:
        conv = rec.conversation('chat')
        with conv.turn('outer'):
            with conv.turn('inner'):
                replay(conv, [])
            replay(conv, [])
        assert any(note['reason'] == 'overlapping_turns' for note in rec.diagnostics)
    assert len([event for event in rows(path) if event['kind'] == 'model.request']) == 1


@pytest.mark.parametrize('strict', [False, True])
def test_ambiguous_choice_counts_all_local_attempts(tmp_path, strict):
    path = tmp_path / 'ambiguous.sqlite'
    with AgentRecorder(path, capture='content', strict=strict) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            selected_choice = choice(conv)
            for _ in range(2):
                with selected_choice.run(local=True) as attempt:
                    attempt.call(lambda: 'equal')
            message = {'role': 'tool', 'content': 'equal'}
            if strict:
                with pytest.raises(IntegrationError, match='attempt_ambiguous'):
                    selected_choice.answer(message)
            else:
                assert selected_choice.answer(message) is message
                replay(conv, [message])
    assert not [link for link in rows(path, 'links') if link['relation'] == 'answers']


def test_explicit_selected_inner_attempt_and_multi_call_handle(tmp_path):
    path = tmp_path / 'attempts.sqlite'
    with AgentRecorder(path, capture='content') as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            selected_choice = choice(conv)
            with selected_choice.run(local=True) as first:
                first.call(lambda: 'equal')
            with selected_choice.run(local=True) as selected_attempt:
                selected_attempt.call(lambda: 'equal')
            answer = selected_attempt.answer({'role': 'tool', 'content': 'equal'})
            with selected_choice.run(local=True) as multi:
                multi.call(lambda: 'equal')
                multi.call(lambda: 'equal')
            ambiguous = multi.answer({'role': 'tool', 'content': 'equal'})
            replay(conv, [answer, ambiguous])
    assert len([link for link in rows(path, 'links') if link['relation'] == 'answers']) == 1
    assert 'attempt_ambiguous' in json.dumps(rows(path))


@pytest.mark.parametrize('reason', ['ordinary_budget', 'writer_failed', 'closing'])
def test_selected_capture_rejection_never_substitutes_earlier(tmp_path, monkeypatch, reason):
    path = tmp_path / 'rejected.sqlite'
    with AgentRecorder(path, capture='content', strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            selected_choice = choice(conv)
            with selected_choice.run(local=True) as first:
                first.call(lambda: 'equal')
            original = rec._recorder.observe
            def reject(kind, **kwargs):
                return CaptureResult('rejected', reason) if kind == 'host.tool_result' else original(kind, **kwargs)
            monkeypatch.setattr(rec._recorder, 'observe', reject)
            with selected_choice.run(local=True) as last:
                assert last.call(lambda: 'equal') == 'equal'
            message = last.answer({'role': 'tool', 'content': 'equal'})
            replay(conv, [message])
    assert not [link for link in rows(path, 'links') if link['relation'] == 'answers']
    assert 'capture_unavailable' in json.dumps(rows(path))


@pytest.mark.parametrize('strict', [False, True])
def test_unsupported_manual_payload_has_actionable_diagnostic(tmp_path, strict):
    with AgentRecorder(tmp_path / 'bad.sqlite', strict=strict) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            if strict:
                with pytest.raises(IntegrationError, match='messages_unavailable'):
                    with conv.model_call({'messages': object()}):
                        pytest.fail('strict preflight should precede native work')
            else:
                with conv.model_call({'messages': object()}):
                    pass
        assert any(note['reason'] == 'messages_unavailable' and note['hint'] for note in rec.diagnostics)


@pytest.mark.parametrize('strict', [False, True])
def test_host_exception_and_cancellation_remain_authoritative(tmp_path, monkeypatch, strict):
    with AgentRecorder(tmp_path / 'error.sqlite', strict=strict) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            original = rec._recorder.observe
            def reject_terminal(kind, **kwargs):
                return CaptureResult('rejected', 'invalid_input') if kind == 'model.response' else original(kind, **kwargs)
            monkeypatch.setattr(rec._recorder, 'observe', reject_terminal)
            for error in (RuntimeError('host failure'), asyncio.CancelledError('cancelled')):
                with pytest.raises(type(error)) as caught:
                    with conv.model_call({'messages': []}):
                        raise error
                assert caught.value is error
            selected_choice = conv.host_call('local', {})
            with selected_choice.run(local=True) as attempt:
                error = RuntimeError('native local failure')
                def fail():
                    raise error
                with pytest.raises(RuntimeError) as caught:
                    attempt.call(fail)
                assert caught.value is error


@pytest.mark.parametrize('content', [{'unsupported': True}, [{'type': 'image', 'url': 'x'}]])
def test_unsupported_prepared_content_is_reported(tmp_path, content):
    with AgentRecorder(tmp_path / 'prepared.sqlite') as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            selected(conv, prepared=True, message={'role': 'tool', 'content': content})
        assert any(note['reason'] == 'prepared_content_unavailable' for note in rec.diagnostics)
        assert conv.prepared_bytes == 0


def test_prepared_byte_and_key_bounds(tmp_path):
    with AgentRecorder(tmp_path / 'limits.sqlite', key_byte_limit=4, prepared_byte_limit=4) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            selected(conv, key='ok', prepared=True)
            selected(conv, key='too-long')
        assert conv.binding_count == 1
        assert conv.prepared_bytes == 0
        assert {'prepared_limit', 'binding_key_invalid'} <= {note['reason'] for note in rec.diagnostics}


def test_configured_key_callback_and_identity_reference_ownership(tmp_path):
    with AgentRecorder(tmp_path / 'identity.sqlite') as rec:
        conv = rec.conversation('chat', key=lambda message: message.get('key'))
        with conv.turn('one'):
            message, _ = selected(conv, message={'role': 'tool', 'content': 'alpha', 'key': 'stable'})
            replay(conv, [deepcopy(message)])
        identity_conv = rec.conversation('identity')
        with identity_conv.turn('one'):
            identity, _ = selected(identity_conv)
        assert identity_conv._bindings[('identity', id(identity))].message is identity
        assert conv._bindings[('key', 'stable')].message is None
        conv.close()
        assert not conv._bindings


def test_local_host_initiated_operation_does_not_invent_model_decision(tmp_path):
    path = tmp_path / 'host.sqlite'
    with AgentRecorder(path, capture='content') as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            with conv.host_call('warmup', {}).run(local=True) as attempt:
                result = attempt.call(lambda: {'ready': True})
            assert result == {'ready': True}
            replay(conv, [attempt.answer({'role': 'tool', 'content': 'ready'})])
    events = rows(path)
    assert not [event for event in events if event['kind'] in ('model.tool_call', 'mcp.request', 'mcp.response')]
    assert not [link for link in rows(path, 'links') if link['relation'] == 'answers']
    assert len([event for event in events if event['kind'] == 'host.dispatch']) == 1


def test_missing_callback_key_cannot_fall_back_to_bound_identity(tmp_path):
    path = tmp_path / 'key-loss.sqlite'
    with AgentRecorder(path, capture='content') as rec:
        conv = rec.conversation('chat', key=lambda message: message.get('key'))
        with conv.turn('one'):
            message, _ = selected(conv, key=None)
            replay(conv, [message])
    assert not [link for link in rows(path, 'links') if link['relation'] == 'answers']
    assert 'binding_key_missing' in json.dumps(rows(path))


def test_strict_overlap_rejection_restores_outer_turn(tmp_path):
    path = tmp_path / 'strict-overlap.sqlite'
    with AgentRecorder(path, capture='content', strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('outer'):
            with pytest.raises(IntegrationError, match='overlapping_turns'):
                with conv.turn('inner'):
                    pass
            replay(conv, [])
    assert len([event for event in rows(path) if event['kind'] == 'model.request']) == 1


def test_predicate_failure_can_only_downgrade_existing_binding(tmp_path):
    path = tmp_path / 'predicate.sqlite'
    def predicate(message):
        raise ValueError('host predicate failure')
    with AgentRecorder(path, capture='content') as rec:
        conv = rec.conversation('chat', is_tool_message=predicate)
        with conv.turn('one'):
            message, _ = selected(conv)
            replay(conv, [message])
    assert not [link for link in rows(path, 'links') if link['relation'] == 'answers']
    assert 'tool_message_predicate_failed' in json.dumps(rows(path))


@pytest.mark.parametrize('strict', [False, True])
def test_invalid_local_context_normal_passthrough_strict_preflight(tmp_path, strict):
    with AgentRecorder(tmp_path / 'invalid-local.sqlite', strict=strict) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            attempt = conv.host_call('local', {}).run()
            called = []
            def native():
                called.append(True)
                return 'native'
            if strict:
                with pytest.raises(IntegrationError, match='local_attempt_required'):
                    attempt.call(native)
                assert not called
            else:
                assert attempt.call(native) == 'native'
                assert called == [True]


def test_retention_policy_passes_through_and_omits_native_content(tmp_path):
    path = tmp_path / 'retention.sqlite'
    seen = []
    def policy(kind, payload, context):
        seen.append(kind)
        return {'policy_id': 'omit', 'omitted_reason': 'host_policy'}
    with AgentRecorder(path, capture='content', retention_policy=policy) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            selected(conv)
    assert {'model.request', 'model.response', 'model.tool_call', 'host.tool_result'} <= set(seen)
    artifacts = rows(path, 'artifacts')
    assert any(row['omitted_reason'] == 'host_policy' for row in artifacts)
    protected = {event['payload_ref'] for event in rows(path) if event['kind'] in seen}
    assert all(row['body_text'] is None or row['representation'] == 'request_refs/2'
               for row in artifacts if row['artifact_id'] in protected)


@pytest.mark.parametrize('strict', [False, True])
def test_cleanup_in_foreign_context_preserves_host_error(tmp_path, strict):
    from contextvars import Context
    with AgentRecorder(tmp_path / 'cleanup.sqlite', strict=strict) as rec:
        conv = rec.conversation('chat')
        turn = conv.turn('one')
        turn.__enter__()
        attempt = conv.host_call('local', {}).run(local=True)
        attempt.__enter__()
        error = RuntimeError('authoritative host failure')
        try:
            assert Context().run(attempt.__exit__, type(error), error, None) is False
            assert Context().run(turn.__exit__, type(error), error, None) is False
        finally:
            # The intentionally wrong context cannot restore the owner's tokens.
            from evidattice.easy import _ACTIVE, _TURN
            _ACTIVE.reset(attempt._token)
            _TURN.reset(turn.token)
        assert any(note['reason'] == 'context_cleanup_failed' for note in rec.diagnostics)


def test_unsupported_prepared_cycle_and_surrogate_key_are_diagnostics(tmp_path):
    cycle = []
    cycle.append(cycle)
    with AgentRecorder(tmp_path / 'invalid-values.sqlite') as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            selected(conv, prepared=True, message={'role': 'tool', 'content': cycle})
            selected(conv, key='\ud800')
        assert {'prepared_content_unavailable', 'binding_key_invalid'} <= {note['reason'] for note in rec.diagnostics}


def test_disabled_answer_is_inert_and_does_not_report_capture_loss(tmp_path):
    for rec in (AgentRecorder(None), AgentRecorder(tmp_path / 'never.sqlite', enabled=False)):
        with rec:
            conv = rec.conversation('disabled')
            with conv.turn('one'):
                selected(conv, prepared=True)
            assert conv.binding_count == 0
            assert rec.diagnostics == ()
    assert list(tmp_path.iterdir()) == []


def test_late_choice_cannot_attach_dispatch_to_later_turn(tmp_path):
    path = tmp_path / 'late-choice.sqlite'
    with AgentRecorder(path, capture='content') as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            with conv.model_call({'messages': []}) as call:
                call.done({'content': 'decision'})
        with conv.turn('two'):
            late = call.choice('echo', {'text': 'alpha'})
            with late.run(local=True) as attempt:
                assert attempt.call(lambda: 'alpha') == 'alpha'
            replay(conv, [attempt.answer({'role': 'tool', 'content': 'alpha'})])
    assert not [event for event in rows(path) if event['kind'] == 'host.dispatch']
    assert not [link for link in rows(path, 'links') if link['relation'] == 'answers']


@pytest.mark.parametrize('strict', [False, True])
def test_actual_capacity_rejection_preserves_local_execution(tmp_path, strict):
    native = {'result': 'unchanged'}
    with AgentRecorder(tmp_path / 'capacity.sqlite', strict=strict,
                       limits={'ordinary_bytes': 1}) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            selected_choice = choice(conv)
            with selected_choice.run(local=True) as attempt:
                assert attempt.call(lambda: native) is native
        assert rec.health().reason_counts['capacity'] > 0


@pytest.mark.parametrize('strict', [False, True])
def test_actual_writer_failure_never_controls_native_work(tmp_path, monkeypatch, strict):
    import threading
    with AgentRecorder(tmp_path / 'writer.sqlite', strict=strict, limits={'batch_items': 1}) as rec:
        failed = threading.Event()
        core = rec._recorder
        persist, writer_failure = core._persist_bundle, core._writer_failure
        def fail_write(connection, bundle):
            if bundle.kind == 'model.request':
                raise sqlite3.OperationalError('controlled writer failure')
            return persist(connection, bundle)
        def failure(current):
            writer_failure(current)
            failed.set()
        monkeypatch.setattr(core, '_persist_bundle', fail_write)
        monkeypatch.setattr(core, '_writer_failure', failure)
        conv = rec.conversation('chat')
        with conv.turn('one'):
            with conv.model_call({'messages': []}) as call:
                assert failed.wait(5), 'The actual writer must enter failed state before native continuation'
                response = {'content': 'native response'}
                assert call.done(response) is response
            selected_choice = call.choice('echo', {})
            with selected_choice.run(local=True) as attempt:
                native = {'native': 'result'}
                assert attempt.call(lambda: native) is native
        assert rec.health().writer_errors == 1
        assert rec.health().state == 'failed'


def test_disabled_recorder_stays_silent_even_when_misused(caplog):
    caplog.set_level(logging.DEBUG, logger='evidattice')
    rec = AgentRecorder(None)
    rec.start()
    conv = rec.conversation('chat')
    with conv.model_call({'messages': []}) as call:  # outside a turn
        assert call.done({'content': 'native'}) == {'content': 'native'}
    rec.close()
    assert [note['reason'] for note in rec.diagnostics] == ['turn_required']
    assert [record for record in caplog.records if record.name == 'evidattice.easy'] == []


def test_note_warning_names_the_reason_only(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger='evidattice')
    rec = AgentRecorder(tmp_path / 'note-warning.sqlite')
    rec.start()
    conv = rec.conversation('chat')
    for _ in range(2):
        with conv.model_call({'messages': []}) as call:
            call.done({'content': 'native'})
    rec.close()
    notes = [record for record in caplog.records if record.name == 'evidattice.easy']
    assert [(record.levelno, record.getMessage()) for record in notes] == [
        (logging.WARNING, 'integration_note reason=turn_required')]


def test_broken_log_handler_cannot_change_host_work(tmp_path):
    class BrokenHandler(logging.Handler):
        def emit(self, record):
            raise RuntimeError('handler failure')

    logger = logging.getLogger('evidattice.easy')
    handler = BrokenHandler()
    logger.addHandler(handler)
    try:
        rec = AgentRecorder(tmp_path / 'broken-handler.sqlite')
        rec.start()
        conv = rec.conversation('chat')
        with conv.model_call({'messages': []}) as call:
            assert call.done({'content': 'native'}) == {'content': 'native'}
        assert rec.close().portable
        assert [note['reason'] for note in rec.diagnostics] == ['turn_required']
    finally:
        logger.removeHandler(handler)


def test_strict_closed_conversation_reports_unavailable_conversation(tmp_path):
    with AgentRecorder(tmp_path / 'closed-conversation.sqlite', strict=True) as rec:
        conv = rec.conversation('chat')
        conv.close()
        with pytest.raises(IntegrationError, match='conversation_unavailable'):
            with conv.model_call({'messages': []}) as call:
                call.done({})


def test_first_note_warning_is_claimed_once_under_threads(tmp_path, caplog, monkeypatch):
    """Threads that hit the same new mistake together log it once."""
    import threading

    from evidattice import easy
    workers = 8
    together = threading.Barrier(workers)

    def paused_min(*values):
        # If the note count is updated through min(), hold every thread at the same count.
        try:
            together.wait(timeout=2)
        except threading.BrokenBarrierError:
            pass
        return min(*values)

    monkeypatch.setattr(easy, 'min', paused_min, raising=False)
    caplog.set_level(logging.WARNING, logger='evidattice')
    rec = AgentRecorder(tmp_path / 'threads/')
    rec.start()
    conv = rec.conversation('chat')
    errors = []

    def work():
        try:
            with conv.model_call({'messages': []}) as call:
                call.done({'content': 'native'})
        except Exception as error:  # pragma: no cover - reported below
            errors.append(repr(error))

    threads = [threading.Thread(target=work) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    rec.close()
    assert errors == [] and not any(thread.is_alive() for thread in threads)
    messages = [record.getMessage() for record in caplog.records if record.name == 'evidattice.easy']
    assert messages == ['integration_note reason=turn_required'], messages


def test_default_agent_recorder_path_content_model_complete_and_disabled_modes(tmp_path, monkeypatch):
    from evidattice.testing import assert_evidence

    for bad_enabled in (0, 1, 'false', None):
        with pytest.raises(ValueError, match='enabled must be boolean'):
            AgentRecorder(tmp_path / 'bad.sqlite', enabled=bad_enabled)

    # Disabled no-op modes create zero files and zero directories.
    disabled_dir = tmp_path / 'disabled-root'
    disabled_dir.mkdir()
    monkeypatch.chdir(disabled_dir)
    for rec in (
        AgentRecorder(None),
        AgentRecorder(enabled=False),
        AgentRecorder(disabled_dir / 'never.sqlite', enabled=False),
        AgentRecorder(str(disabled_dir / 'never-dir') + '/', enabled=False),
    ):
        with rec:
            assert rec.path is None
            conv = rec.conversation('noop')
            with conv.turn('one'):
                msg, _ = selected(conv, message={'role': 'tool', 'tool_call_id': 'tc1', 'content': 'alpha'})
                replay(conv, [dict(msg)])
            assert rec.diagnostics == ()
    assert list(disabled_dir.iterdir()) == []

    # Default AgentRecorder() writes ./evidattice.sqlite with capture='content' and model_complete=True.
    work_ok = tmp_path / 'default-ok'
    work_ok.mkdir()
    monkeypatch.chdir(work_ok)
    with AgentRecorder() as rec:
        conv = rec.conversation('chat')
        with conv.turn('echo'):
            msg, _ = selected(conv, value='alpha',
                              message={'role': 'tool', 'tool_call_id': 'tc_ok', 'content': 'alpha'})
            replay(conv, [
                {'role': 'user', 'content': 'echo'},
                {'role': 'assistant', 'content': None},
                dict(msg),
            ])
    default_db = work_ok / 'evidattice.sqlite'
    assert default_db.is_file()
    run_row, = rows(default_db, 'runs')
    assert json.loads(run_row['coverage_json'])['model_complete'] is True
    artifacts = rows(default_db, 'artifacts')
    assert any(row['body_text'] and 'alpha' in row['body_text'] for row in artifacts)
    gate_ok = assert_evidence()
    assert gate_ok['data']['status'] == 'pass'

    # Mutating a dict(tool_msg) copy still auto-binds and fails answer_comparisons (VERDICT: FAIL).
    work_bad = tmp_path / 'default-mutated'
    work_bad.mkdir()
    monkeypatch.chdir(work_bad)
    with AgentRecorder() as rec:
        conv = rec.conversation('chat')
        with conv.turn('echo'):
            msg, _ = selected(conv, value='alpha',
                              message={'role': 'tool', 'tool_call_id': 'tc_bad', 'content': 'alpha'})
            tampered = dict(msg)
            tampered['content'] = 'tampered'
            replay(conv, [{'role': 'user', 'content': 'echo'}, tampered])
    with pytest.raises(AssertionError, match='VERDICT: FAIL'):
        assert_evidence()

    # Explicit opt-outs (capture='metadata', all_model_calls_recorded=False) stay respected.
    opt_out = tmp_path / 'opt-out.sqlite'
    with AgentRecorder(opt_out, capture='metadata', all_model_calls_recorded=False) as rec:
        conv = rec.conversation('chat')
        with conv.turn('echo'):
            msg, _ = selected(conv, value='secret-body')
            replay(conv, [msg])
    assert json.loads(rows(opt_out, 'runs')[0]['coverage_json'])['model_complete'] is False
    opt_artifacts = rows(opt_out, 'artifacts')
    assert all(row['body_text'] is None or row['representation'] == 'request_refs/2' for row in opt_artifacts)
    assert all('secret-body' not in (row['body_text'] or '') for row in opt_artifacts)


def test_answer_autobind_omitted_retries_and_duplicate_tool_call_id_conflict(tmp_path):
    from evidattice.testing import assert_evidence

    # 1. Omitting attempt.answer() leaves tool message unresolved (never guesses from tool_call_id).
    omitted_path = tmp_path / 'omitted.sqlite'
    with AgentRecorder(omitted_path) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            c = choice(conv)
            with c.run(local=True) as att:
                att.call(lambda: 'alpha')
            replay(conv, [{'role': 'tool', 'tool_call_id': 'tc_unanswered', 'content': 'alpha'}])
    assert not [link for link in rows(omitted_path, 'links') if link['relation'] == 'answers']
    assert 'binding_key_missing' in json.dumps(rows(omitted_path))

    # 2. Retried choice.run() without answer() never indexes tool_call_id; explicit answer on retry binds to 2nd only.
    retry_path = tmp_path / 'retry.sqlite'
    with AgentRecorder(retry_path) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            c = choice(conv)
            with c.run(local=True) as first_retry:
                first_retry.call(lambda: 'stale-first')
            with c.run(local=True) as second_retry:
                second_retry.call(lambda: 'fresh-second')
            msg = second_retry.answer({'role': 'tool', 'tool_call_id': 'tc_retry', 'content': 'fresh-second'})
            assert conv.binding_count == 1
            assert rec.diagnostics == ()
            replay(conv, [dict(msg)])
    local_results = [e for e in rows(retry_path) if e['kind'] == 'host.tool_result']
    assert len(local_results) == 2
    retry_links = [link for link in rows(retry_path, 'links') if link['relation'] == 'answers']
    assert len(retry_links) == 1
    assert json.loads(retry_links[0]['details_json'])['result_event_id'] == local_results[1]['event_id']
    assert json.loads(retry_links[0]['details_json'])['result_event_id'] != local_results[0]['event_id']

    # Retried choice.run() where NO attempt calls answer() never auto-binds tool_call_id.
    retry_unanswered = tmp_path / 'retry-unanswered.sqlite'
    with AgentRecorder(retry_unanswered) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            c = choice(conv)
            with c.run(local=True) as first_retry:
                first_retry.call(lambda: 'stale-first')
            with c.run(local=True) as second_retry:
                second_retry.call(lambda: 'fresh-second')
            replay(conv, [{'role': 'tool', 'tool_call_id': 'tc_retry_none', 'content': 'fresh-second'}])
    assert not [link for link in rows(retry_unanswered, 'links') if link['relation'] == 'answers']
    assert 'binding_key_missing' in json.dumps(rows(retry_unanswered))

    # 3. Duplicate tool_call_id across two distinct attempts reports binding_conflict instead of guessing.
    for strict in (False, True):
        dup_path = tmp_path / f'dup-{strict}.sqlite'
        with AgentRecorder(dup_path, strict=strict) as rec:
            conv = rec.conversation('chat')
            with conv.turn('one'):
                m1, _ = selected(conv, value='one',
                                 message={'role': 'tool', 'tool_call_id': 'dup_id', 'content': 'one'})
                if strict:
                    with pytest.raises(IntegrationError, match='binding_conflict'):
                        selected(conv, value='two',
                                 message={'role': 'tool', 'tool_call_id': 'dup_id', 'content': 'two'})
                else:
                    m2, _ = selected(conv, value='two',
                                     message={'role': 'tool', 'tool_call_id': 'dup_id', 'content': 'two'})
                    replay(conv, [dict(m1), dict(m2)])
            assert any(note['reason'] == 'binding_conflict' for note in rec.diagnostics)
        if not strict:
            assert not [link for link in rows(dup_path, 'links') if link['relation'] == 'answers']
            assert 'binding_conflict' in json.dumps(rows(dup_path))

    # 4. Identity reuse conflict also poisons tool_call_id fallback so dict(msg) cannot bypass conflict.
    reuse_path = tmp_path / 'reuse.sqlite'
    with AgentRecorder(reuse_path) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            shared = {'role': 'tool', 'tool_call_id': 'reused_id', 'content': 'one'}
            selected(conv, value='one', message=shared)
            selected(conv, value='two', message=shared)
            replay(conv, [dict(shared)])
    assert not [link for link in rows(reuse_path, 'links') if link['relation'] == 'answers']
    assert 'binding_conflict' in json.dumps(rows(reuse_path))

    # 5. binding_limit=1 counts primary bindings, not the secondary tool_call_id alias.
    limit_path = tmp_path / 'limit.sqlite'
    with AgentRecorder(limit_path, binding_limit=1) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            m1, _ = selected(conv, value='one',
                             message={'role': 'tool', 'tool_call_id': 'tc_limit_1', 'content': 'one'})
            m2, _ = selected(conv, value='two',
                             message={'role': 'tool', 'tool_call_id': 'tc_limit_2', 'content': 'two'})
            assert conv.binding_count == 1
            replay(conv, [dict(m1), dict(m2)])
        assert any(note['reason'] == 'binding_limit' for note in rec.diagnostics)
    assert len([link for link in rows(limit_path, 'links') if link['relation'] == 'answers']) == 1


def test_conversation_key_callback_ignores_non_tool_messages_and_flags_missing_tool_keys(tmp_path):
    from evidattice.testing import assert_evidence

    # Mixed [user, assistant, tool] with key= callback passes without poisoning non-tool messages.
    ok_path = tmp_path / 'key-mixed.sqlite'
    with AgentRecorder(ok_path, strict=True) as rec:
        conv = rec.conversation('chat', key=lambda m: m.get('tool_call_id'))
        with conv.turn('ask'):
            msg, _ = selected(conv, value='42',
                              message={'role': 'tool', 'tool_call_id': 'tc_k1', 'content': '42'})
            replay(conv, [
                {'role': 'user', 'content': 'ask'},
                {'role': 'assistant', 'content': None, 'tool_calls': []},
                deepcopy(msg),
            ])
        assert rec.diagnostics == ()
    assert assert_evidence(ok_path)['data']['status'] == 'pass'

    # Missing key on an actual tool message (or predicate-matched message) STILL emits binding_key_missing.
    missing_path = tmp_path / 'key-missing-tool.sqlite'
    with AgentRecorder(missing_path) as rec:
        conv = rec.conversation(
            'chat',
            is_tool_message=lambda m: m.get('source') == 'tool',
            key=lambda m: m.get('tool_call_id'),
        )
        with conv.turn('ask'):
            replay(conv, [
                {'role': 'user', 'content': 'ask'},
                {'role': 'tool', 'content': 'no-id'},
                {'role': 'system', 'source': 'tool', 'content': 'pred-no-id'},
            ])
        counts = {note['reason']: note['count'] for note in rec.diagnostics}
        assert counts == {'binding_key_missing': 2}
    req, = [json.loads(e['details_json']) for e in rows(missing_path) if e['kind'] == 'model.request']
    assert req['unresolved_answers'] == [
        {'pointer': '/messages/1/content', 'reason': 'binding_key_missing'},
        {'pointer': '/messages/2/content', 'reason': 'binding_key_missing'},
    ]


def test_uncalled_create_strict_and_host_exception_preservation(tmp_path):
    # Clean exit without calling call.create() raises IntegrationError under strict=True.
    strict_path = tmp_path / 'uncalled-strict.sqlite'
    with AgentRecorder(strict_path, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            with pytest.raises(IntegrationError, match='model_create_missing'):
                with conv.model_call({'messages': []}, create=lambda **kw: None):
                    pass
        assert any(note['reason'] == 'model_create_missing' for note in rec.diagnostics)

    # Non-strict records diagnostic without raising.
    non_strict_path = tmp_path / 'uncalled-nonstrict.sqlite'
    with AgentRecorder(non_strict_path, strict=False) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            with conv.model_call({'messages': []}, create=lambda **kw: None):
                pass
        assert [note['reason'] for note in rec.diagnostics] == ['model_create_missing']

    # Host exception inside model_call before call.create() is never masked by model_create_missing.
    exc_path = tmp_path / 'uncalled-exc.sqlite'
    with AgentRecorder(exc_path, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            boom = RuntimeError('host aborted before create')
            with pytest.raises(RuntimeError) as caught:
                with conv.model_call({'messages': []}, create=lambda **kw: None):
                    raise boom
            assert caught.value is boom
        assert rec.diagnostics == ()


def test_conversation_turn_forwards_conditions_and_filters_via_find_turns(tmp_path):
    import hashlib
    from evidattice import inspect as ev_inspect

    path = tmp_path / 'turn-conditions.sqlite'
    cond_a = {'variant': 'A', 'temp': 0}
    cond_b = {'variant': 'B', 'temp': 0.5}
    with AgentRecorder(path) as agent:
        with agent.conversation('exp') as conv:
            with conv.turn('prompt-a', conditions=cond_a, dataset_item_id='q1', repeat_index=0):
                replay(conv, [])
            with conv.turn('prompt-b', conditions=cond_b, dataset_item_id='q1', repeat_index=1):
                replay(conv, [])
            # Invalid conditions (non-JSON / MISSING) must reject cleanly without harming neighbors.
            with conv.turn('prompt-bad', conditions=object()):
                pass
            with conv.turn('prompt-missing', conditions=MISSING):
                pass
    turn_rows = rows(path, 'turns')
    assert len(turn_rows) == 2
    assert [json.loads(r['conditions_json']) for r in turn_rows] == [cond_a, cond_b]
    assert [(r['dataset_item_id'], r['repeat_index']) for r in turn_rows] == [('q1', 0), ('q1', 1)]

    key_a = hashlib.sha256(json.dumps(cond_a, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    key_b = hashlib.sha256(json.dumps(cond_b, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    res_a = ev_inspect.find_turns(path, filters={'condition_key': key_a})
    res_b = ev_inspect.find_turns(path, filters={'condition_key': key_b})
    assert res_a['ok'] and len(res_a['data']['items']) == 1
    assert res_a['data']['items'][0]['turn']['conditions'] == cond_a
    assert res_b['ok'] and len(res_b['data']['items']) == 1
    assert res_b['data']['items'][0]['turn']['conditions'] == cond_b


def test_top_level_lazy_exports_and_sys_modules_isolation(tmp_path):
    src_dir = str(Path(__file__).resolve().parents[1] / 'src')
    env = {**os.environ, 'PYTHONPATH': src_dir, 'PYTHONDONTWRITEBYTECODE': '1'}
    probe = """
import sys
import evidattice

lazy_mods = (
    'evidattice._recorder', 'evidattice._storage', 'evidattice._capture',
    'evidattice.easy', 'evidattice.behavior', 'evidattice.testing', 'evidattice.inspect',
    'asyncio', 'sqlite3', 'logging',
)
sdk_mods = ('openai', 'mcp', 'mcp_types', 'httpx2')
assert not any(m in sys.modules for m in lazy_mods), [m for m in lazy_mods if m in sys.modules]
assert not any(m in sys.modules for m in sdk_mods), [m for m in sdk_mods if m in sys.modules]

expected_all = {
    'Recorder', 'RecorderError', 'MISSING',
    'AgentRecorder', 'IntegrationError', 'BehaviorRecorder',
    'assert_evidence', 'EvidenceReadError', 'inspect',
}
assert set(evidattice.__all__) == expected_all
assert expected_all <= set(dir(evidattice))

# Accessing MISSING and RecorderError does not load _recorder or optional facades.
missing = evidattice.MISSING
rec_err = evidattice.RecorderError
assert 'evidattice._recorder' not in sys.modules
assert 'evidattice.easy' not in sys.modules

# Accessing Recorder loads _recorder (and attaches logging.NullHandler on evidattice), not facades.
rec_cls = evidattice.Recorder
assert 'evidattice._recorder' in sys.modules
assert 'evidattice.easy' not in sys.modules
assert 'evidattice.behavior' not in sys.modules
assert 'evidattice.testing' not in sys.modules
assert 'evidattice.inspect' not in sys.modules
import logging
assert any(isinstance(h, logging.NullHandler) for h in logging.getLogger('evidattice').handlers)

# Accessing AgentRecorder loads only evidattice.easy.
ar = evidattice.AgentRecorder
assert 'evidattice.easy' in sys.modules
assert 'evidattice.behavior' not in sys.modules
assert 'evidattice.testing' not in sys.modules
assert 'evidattice.inspect' not in sys.modules

from evidattice import (
    Recorder, RecorderError, MISSING,
    AgentRecorder, IntegrationError, BehaviorRecorder,
    assert_evidence, EvidenceReadError, inspect,
)
import evidattice._recorder, evidattice._types, evidattice._values
import evidattice.easy, evidattice.behavior, evidattice.testing, evidattice.inspect
assert rec_cls is Recorder is evidattice._recorder.Recorder
assert rec_err is RecorderError is evidattice._types.RecorderError
assert missing is MISSING is evidattice._values.MISSING
assert ar is AgentRecorder is evidattice.easy.AgentRecorder
assert IntegrationError is evidattice.easy.IntegrationError
assert BehaviorRecorder is evidattice.behavior.BehaviorRecorder
assert assert_evidence is evidattice.testing.assert_evidence
assert EvidenceReadError is evidattice.testing.EvidenceReadError
assert inspect is evidattice.inspect
assert not any(m in sys.modules for m in sdk_mods)

try:
    _ = evidattice.no_such_export
except AttributeError:
    pass
else:
    raise AssertionError('Expected AttributeError for unknown export')
"""
    completed = subprocess.run([sys.executable, '-B', '-c', probe], cwd=tmp_path, env=env,
                               capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stderr


def test_answer_mcp_duck_typed_zero_sdk_and_choice_helper(tmp_path):
    from evidattice import assert_evidence

    path = tmp_path / 'answer-mcp.sqlite'
    with AgentRecorder(path, strict=True) as rec:
        conv = rec.conversation('mcp-duck')
        with conv.turn('duck-typed mcp answers'):
            # 1-block dict result with explicit tool_call_id via attempt.answer_mcp.
            with conv.model_call({'messages': [{'role': 'user', 'content': 'go'}]}) as c1:
                c1.done({'tool': 'echo'})
            ch1 = c1.choice('echo', {'x': 1}, tool_call_id='tc_one')
            with ch1.run(local=True) as att1:
                att1.call(lambda: '42')
            m1 = att1.answer_mcp({'content': [{'type': 'text', 'text': '42'}]})
            assert m1 == {'role': 'tool', 'tool_call_id': 'tc_one', 'content': '42'}

            # Multi-block SimpleNamespace result via choice.answer_mcp + transform -> prepared=True.
            with conv.model_call({'messages': [{'role': 'user', 'content': 'go2'}]}) as c2:
                c2.done({'tool': 'echo'})
            ch2 = c2.choice('echo', {'x': 2}, tool_call_id='tc_two')
            with ch2.run(local=True) as att2:
                att2.call(lambda: [{'type': 'text', 'text': 'a'}, {'type': 'text', 'text': 'b'}])
            m2 = ch2.answer_mcp(
                SimpleNamespace(
                    result_type='complete',
                    structured_content=None,
                    content=[
                        SimpleNamespace(type='text', text='a'),
                        SimpleNamespace(type='text', text='b'),
                    ],
                ),
                transform=lambda parts: ' | '.join(parts),
            )
            assert m2 == {'role': 'tool', 'tool_call_id': 'tc_two', 'content': 'a | b'}

            # Multi-block without transform -> list of text blocks, explicit tool_call_id override.
            with conv.model_call({'messages': [{'role': 'user', 'content': 'go3'}]}) as c3:
                c3.done({'tool': 'echo'})
            ch3 = c3.choice('echo', {'x': 3}, tool_call_id='tc_three')
            with ch3.run(local=True) as att3:
                att3.call(lambda: [{'type': 'text', 'text': 'x'}, {'type': 'text', 'text': 'y'}])
            m3 = att3.answer_mcp(
                {'result_type': 'complete', 'content': [{'type': 'text', 'text': 'x'}, {'type': 'text', 'text': 'y'}]},
                tool_call_id='tc_override',
            )
            assert m3 == {
                'role': 'tool',
                'tool_call_id': 'tc_override',
                'content': [{'type': 'text', 'text': 'x'}, {'type': 'text', 'text': 'y'}],
            }

            # Structured content alongside nonempty text blocks is accepted.
            m_sc_snake = att1.answer_mcp(
                {'content': [{'type': 'text', 'text': '42'}], 'structured_content': {'k': 1}},
                tool_call_id='tc_sc1',
            )
            assert m_sc_snake == {'role': 'tool', 'tool_call_id': 'tc_sc1', 'content': '42'}
            m_sc_camel = att1.answer_mcp(
                SimpleNamespace(
                    result_type='complete',
                    structuredContent={'k': 2},
                    content=[SimpleNamespace(type='text', text='42')],
                ),
                tool_call_id='tc_sc2',
            )
            assert m_sc_camel == {'role': 'tool', 'tool_call_id': 'tc_sc2', 'content': '42'}

            # Unsupported shapes raise ValueError; bad transform return raises TypeError; bad tool_call_id raises ValueError.
            for bad in (
                None,
                'raw',
                {'content': []},
                {'content': [], 'structured_content': {'k': 1}},
                {'content': [], 'structuredContent': {'k': 1}},
                {'result_type': 'input_required', 'content': [{'type': 'text', 'text': 'hi'}]},
                {'content': [{'type': 'image', 'data': 'AA=='}]},
                {'content': [{'type': 'image', 'data': 'AA=='}], 'structured_content': {'k': 1}},
                {'content': [{'type': 'text', 'text': 123}]},
                SimpleNamespace(result_type='claimed', content=[SimpleNamespace(type='text', text='x')]),
            ):
                with pytest.raises(ValueError, match='complete nonempty text-only MCP result'):
                    att1.answer_mcp(bad)
            with pytest.raises(TypeError, match='return.*str'):
                att1.answer_mcp({'content': [{'type': 'text', 'text': 'ok'}]}, transform=lambda parts: 123)
            for bad_id in ('', 123, True):
                with pytest.raises(ValueError, match='tool_call_id'):
                    att1.answer_mcp({'content': [{'type': 'text', 'text': 'ok'}]}, tool_call_id=bad_id)

            replay(conv, [dict(m1), dict(m2), dict(m3)])
    assert assert_evidence(path)['data']['status'] == 'pass'


def test_sync_anyllm_omits_transport_options_without_openai_module(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, 'openai', None)
    seen = []

    def sync_completion(model, messages, *, timeout=None, session_label=None, temperature=None, **kwargs):
        seen.append({'model': model, 'timeout': timeout, 'session_label': session_label, 'temperature': temperature})
        return {'id': 'dummy'}

    sync_completion.__module__ = 'any_llm.api'
    path = tmp_path / 'sync-anyllm-no-openai.sqlite'
    with AgentRecorder(path) as rec:
        conv = rec.conversation('sync-anyllm-core')
        with conv.turn('hello', conditions={'provider': 'ollama'}):
            with conv.model_call(
                {
                    'model': 'ollama:qwen',
                    'messages': [{'role': 'user', 'content': 'hello'}],
                    'temperature': 0,
                    'timeout': 15,
                    'session_label': 'private-session',
                },
                create=sync_completion,
            ) as call:
                out = call.create()
                assert out == {'id': 'dummy'}
    assert seen == [{'model': 'ollama:qwen', 'timeout': 15, 'session_label': 'private-session', 'temperature': 0}]
    req_event, = [e for e in rows(path) if e['kind'] == 'model.request']
    artifacts = {a['artifact_id']: a for a in rows(path, 'artifacts')}
    manifest = json.loads(artifacts[req_event['payload_ref']]['body_text'])
    template = json.loads(artifacts[manifest['template_ref']]['body_text'])
    assert template['model'] == 'ollama:qwen' and template['temperature'] == 0
    assert 'timeout' not in template and 'session_label' not in template


def test_agent_recorder_run_id_lifecycle(tmp_path):
    path = tmp_path / 'lifecycle.sqlite'
    rec = AgentRecorder(path)
    assert rec.run_id is None
    with rec:
        first_id = rec.run_id
        assert isinstance(first_id, str) and first_id == rec._recorder.run_id
    # Preserved after close()/__exit__().
    assert rec.run_id == first_id

    # Replaced on a new start(), preserved after close(), cleared on start(None).
    rec.start()
    second_id = rec.run_id
    assert isinstance(second_id, str) and second_id != first_id
    rec.close()
    assert rec.run_id == second_id

    rec.start(None)
    assert rec.run_id is None and rec.path is None
    rec.close()
    assert rec.run_id is None

    disabled = AgentRecorder(path, enabled=False)
    assert disabled.run_id is None
    with disabled:
        assert disabled.run_id is None
    assert disabled.run_id is None

    null_rec = AgentRecorder(None)
    assert null_rec.run_id is None
    with null_rec:
        assert null_rec.run_id is None
    assert null_rec.run_id is None


def test_autobind_binding_limit_poisoning_and_unbound_reuse_protection(tmp_path):
    from evidattice.testing import assert_evidence

    # 1. Hitting binding_limit while reusing an existing tool_call_id poisons the fallback alias.
    limit_path = tmp_path / 'limit-same-tc.sqlite'
    with AgentRecorder(limit_path, binding_limit=1) as rec:
        conv = rec.conversation('chat')
        with conv.turn('overflow'):
            m1, _ = selected(conv, value='one',
                             message={'role': 'tool', 'tool_call_id': 'tc_same', 'content': 'one'})
            m2, _ = selected(conv, value='two',
                             message={'role': 'tool', 'tool_call_id': 'tc_same', 'content': 'two'})
            assert conv.binding_count == 1
            replay(conv, [m1, m2])
            replay(conv, [dict(m1), dict(m2)])
        assert any(note['reason'] == 'binding_limit' for note in rec.diagnostics)
    requests = [json.loads(e['details_json']) for e in rows(limit_path) if e['kind'] == 'model.request']
    assert requests[-2]['unresolved_answers'] == [
        {'pointer': '/messages/1/content', 'reason': 'binding_limit'},
    ]
    assert requests[-1]['unresolved_answers'] == [
        {'pointer': '/messages/0/content', 'reason': 'binding_limit'},
        {'pointer': '/messages/1/content', 'reason': 'binding_limit'},
    ]
    assert len([link for link in rows(limit_path, 'links') if link['relation'] == 'answers']) == 1

    # 2. Unbound message sharing tool_call_id with differing content cannot steal a binding in either order.
    for order in ('bound_first', 'unbound_first'):
        steal_path = tmp_path / f'steal-{order}.sqlite'
        with AgentRecorder(steal_path, strict=True) as rec:
            conv = rec.conversation('chat')
            with conv.turn('collision'):
                m1, _ = selected(conv, value='alpha',
                                 message={'role': 'tool', 'tool_call_id': 'tc_shared', 'content': 'alpha'})
                unbound = {'role': 'tool', 'tool_call_id': 'tc_shared', 'content': 'unrelated'}
                msgs = [m1, unbound] if order == 'bound_first' else [unbound, m1]
                replay(conv, msgs)
        req = [json.loads(e['details_json']) for e in rows(steal_path) if e['kind'] == 'model.request'][-1]
        expected_ptr = '/messages/1/content' if order == 'bound_first' else '/messages/0/content'
        assert req['unresolved_answers'] == [{'pointer': expected_ptr, 'reason': 'binding_conflict'}]
        assert len([link for link in rows(steal_path, 'links') if link['relation'] == 'answers']) == 1

    # 3. Identical duplicates, single shallow copy, and single tampered copy keep existing behavior.
    dup_ok = tmp_path / 'identical-dup.sqlite'
    with AgentRecorder(dup_ok, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('dup'):
            m1, _ = selected(conv, value='alpha',
                             message={'role': 'tool', 'tool_call_id': 'tc_dup', 'content': 'alpha'})
            replay(conv, [dict(m1), dict(m1)])
    assert assert_evidence(dup_ok)['data']['status'] == 'pass'

    tamper_path = tmp_path / 'single-tamper.sqlite'
    with AgentRecorder(tamper_path, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('tamper'):
            m1, _ = selected(conv, value='alpha',
                             message={'role': 'tool', 'tool_call_id': 'tc_tamper', 'content': 'alpha'})
            tampered = dict(m1)
            tampered['content'] = 'tampered'
            replay(conv, [{'role': 'user', 'content': 'tamper'}, tampered])
    with pytest.raises(AssertionError, match='VERDICT: FAIL'):
        assert_evidence(tamper_path)


def test_manual_choice_provider_ref_retention_context_and_safe_degradation(tmp_path):
    # 1. Manual 1-arg and 2-arg call.choice forward provider_ref into model.tool_call and retention context.
    seen_contexts = []

    def ok_policy(kind, payload, context):
        seen_contexts.append((kind, dict(context)))
        return {'policy_id': 'keep', 'retained': payload}

    ref_path = tmp_path / 'manual-ref.sqlite'
    with AgentRecorder(ref_path, retention_policy=ok_policy, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('manual choices'):
            with conv.model_call({'messages': [{'role': 'user', 'content': 'go'}]}) as call:
                call.done({'ok': True})
            c1 = call.choice({'id': 'call_one', 'function': {'name': 'echo', 'arguments': '{"x": 1}'}})
            c2 = call.choice('echo', {'x': 2}, tool_call_id='call_two')
            assert c1.name == 'echo' and c1.arguments == {'x': 1}
            assert c2.name == 'echo' and c2.arguments == {'x': 2}
    decisions = [json.loads(e['details_json']) for e in rows(ref_path) if e['kind'] == 'model.tool_call']
    assert [d['provider_ref'] for d in decisions] == ['call_one', 'call_two']
    decision_contexts = [ctx for kind, ctx in seen_contexts if kind == 'model.tool_call']
    assert decision_contexts == [
        {'name': 'echo', 'provider_ref': 'call_one'},
        {'name': 'echo', 'provider_ref': 'call_two'},
    ]

    # 2. Invalid retention callback on manual model.request degrades safely instead of dropping the event.
    bad_path = tmp_path / 'manual-bad-retention.sqlite'

    def bad_policy(kind, payload, context):
        if kind == 'model.request':
            return {'policy_id': 'broken', 'retained': {'dropped_messages': True}}
        return {'policy_id': 'keep', 'retained': payload}

    with AgentRecorder(bad_path, retention_policy=bad_policy, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('bad retention'):
            with conv.model_call({'messages': [{'role': 'user', 'content': 'secret-text'}]}) as call:
                call.done({'content': 'ok'})
        assert any(note['reason'] == 'retention_unavailable' for note in rec.diagnostics)
    req_event, = [e for e in rows(bad_path) if e['kind'] == 'model.request']
    assert req_event['payload_ref'] is not None
    artifacts = rows(bad_path, 'artifacts')
    assert all('secret-text' not in (row['body_text'] or '') for row in artifacts)
    assert any(row['omitted_reason'] == 'retention_policy_failed' for row in artifacts)


def test_choice_refuse_and_defer_record_dispatches_and_pass_gate(tmp_path):
    from evidattice import assert_evidence, inspect as ev_inspect

    # 1. Refused and deferred tool choices pass decision_accountability and gate.
    for action in ('refuse', 'defer'):
        path = tmp_path / f'choice-{action}.sqlite'
        with AgentRecorder(path, strict=True) as rec:
            conv = rec.conversation('chat')
            with conv.turn(f'handle {action}'):
                with conv.model_call({'messages': [{'role': 'user', 'content': 'delete everything'}]}) as call:
                    call.done({'tool_calls': [{'name': 'rm', 'arguments': {'target': '/'}}]})
                ch = call.choice('rm', {'target': '/'}, tool_call_id='call_rm')
                receipt = ch.refuse() if action == 'refuse' else ch.defer()
                assert receipt is not None and receipt.status == 'accepted'
        dispatches = [e for e in rows(path) if e['kind'] == 'host.dispatch']
        assert len(dispatches) == 1
        assert dispatches[0]['state'] == action
        assert dispatches[0]['name'] == 'rm'
        details = json.loads(dispatches[0]['details_json'])
        assert details['complete'] is True and len(details['decision_event_ids']) == 1
        assert assert_evidence(path)['data']['status'] == 'pass'
        assert ev_inspect.explain(path)['data']['flags']['forwarded_change'] is False

    # 2. Outside originating live turn -> notes attempt_context_unavailable, records no dispatch, returns None.
    late_path = tmp_path / 'choice-late-refuse.sqlite'
    with AgentRecorder(late_path, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            ch = choice(conv)
        assert ch.refuse() is None
        with conv.turn('two'):
            assert ch.defer() is None
        assert any(note['reason'] == 'attempt_context_unavailable' for note in rec.diagnostics)
    assert not [e for e in rows(late_path) if e['kind'] == 'host.dispatch']

    # 3. Disabled recorder returns None silently.
    with AgentRecorder(None) as disabled:
        conv = disabled.conversation('chat')
        with conv.turn('one'):
            ch = conv.host_call('rm', {})
            assert ch.refuse() is None and ch.defer() is None
        assert disabled.diagnostics == ()


def test_sync_anyllm_credential_hygiene_allowlist_and_cancelled_sync_stream(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, 'openai', None)
    seen = []
    secret_key = 'sk-secret-api-key-never-persist'
    secret_header = 'Bearer secret-header-token-never-persist'
    unknown_secret = 'unknown-custom-secret-never-persist'

    def sync_completion(model, messages, **kwargs):
        seen.append({'model': model, 'messages': messages, **kwargs})
        return {'id': 'dummy'}

    sync_completion.__module__ = 'any_llm.api'

    # 1. Credential & transport kwargs are stripped while allowed body keys are preserved.
    cred_path = tmp_path / 'sync-anyllm-creds.sqlite'
    with AgentRecorder(cred_path) as rec:
        conv = rec.conversation('sync-creds')
        with conv.turn('strip secrets'):
            with conv.model_call(
                {
                    'model': 'ollama:qwen',
                    'messages': [{'role': 'user', 'content': 'hello'}],
                    'temperature': 0.2,
                    'num_ctx': 2048,
                    'api_key': secret_key,
                    'api_base': 'http://127.0.0.1:11434',
                    'base_url': 'http://127.0.0.1:11434/v1',
                    'headers': {'Authorization': secret_header},
                    'extra_headers': {'X-Secret': secret_header},
                    'extra_query': {'token': secret_key},
                    'timeout': 15,
                    'session_label': 'private-session',
                    'client_args': {'verify': False},
                    'provider': 'ollama',
                },
                create=sync_completion,
            ) as call:
                assert call.create() == {'id': 'dummy'}
            assert 'request_unavailable' not in call.evidence.losses
            # projection_failed loss is forwarded onto rec.diagnostics.
            assert 'projection_failed' in call.evidence.losses
        assert any(note['reason'] == 'capture_unavailable' for note in rec.diagnostics)

    assert seen[0]['api_key'] == secret_key and seen[0]['headers'] == {'Authorization': secret_header}
    artifacts = rows(cred_path, 'artifacts')
    blob = json.dumps(artifacts, ensure_ascii=False)
    for forbidden in (secret_key, secret_header, 'api_key', 'api_base', 'base_url',
                      'headers', 'extra_headers', 'extra_query', 'timeout',
                      'session_label', 'client_args', 'provider'):
        assert forbidden not in blob
    req_event, = [e for e in rows(cred_path) if e['kind'] == 'model.request']
    artifact_map = {a['artifact_id']: a for a in artifacts}
    manifest = json.loads(artifact_map[req_event['payload_ref']]['body_text'])
    template = json.loads(artifact_map[manifest['template_ref']]['body_text'])
    assert template['model'] == 'ollama:qwen' and template['temperature'] == 0.2 and template['num_ctx'] == 2048

    # 2. Unknown kwargs are rejected by the allowlist so secrets never enter SQLite.
    unknown_path = tmp_path / 'sync-anyllm-unknown.sqlite'
    with AgentRecorder(unknown_path) as rec:
        conv = rec.conversation('sync-unknown')
        with conv.turn('reject unknown'):
            with conv.model_call(
                {
                    'model': 'ollama:qwen',
                    'messages': [{'role': 'user', 'content': 'hello'}],
                    'custom_auth_token': unknown_secret,
                },
                create=sync_completion,
            ) as call:
                assert call.create() == {'id': 'dummy'}
            assert 'request_unavailable' in call.evidence.losses
        assert any(note['reason'] == 'capture_unavailable' for note in rec.diagnostics)
    assert unknown_secret not in json.dumps(rows(unknown_path, 'artifacts'), ensure_ascii=False)

    # 3. _ObservedSyncStream.__exit__ preserves 'cancelled' state when native lacks __exit__.
    closed_native = []

    class _NoExitStream:
        def __iter__(self):
            return self
        def __next__(self):
            return {'chunk': 1}
        def close(self):
            closed_native.append(True)

    def sync_stream_completion(model, messages, *, stream=None, **kwargs):
        return _NoExitStream()

    sync_stream_completion.__module__ = 'any_llm.api'
    cancel_path = tmp_path / 'sync-stream-cancel.sqlite'
    with AgentRecorder(cancel_path) as rec:
        conv = rec.conversation('sync-cancel')
        with conv.turn('cancel stream'):
            with pytest.raises(asyncio.CancelledError):
                with conv.model_call(
                    {'model': 'ollama:qwen', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True},
                    create=sync_stream_completion,
                ) as call:
                    with call.create():
                        raise asyncio.CancelledError('stop')
    assert closed_native == [True]
    resp, = [e for e in rows(cancel_path) if e['kind'] == 'model.response']
    assert resp['state'] == 'cancelled'


@pytest.mark.parametrize('capture', ['content', 'metadata'])
@pytest.mark.parametrize('action', ['refuse', 'defer'])
@pytest.mark.parametrize('style', ['one_step_str', 'one_step_dict', 'two_step'])
def test_choice_refuse_and_defer_tool_reply_binding_and_tamper(tmp_path, capture, action, style):
    from evidattice import assert_evidence, inspect as ev_inspect

    def run_case(name, *, tamper=False):
        path = tmp_path / f'{name}.sqlite'
        with AgentRecorder(path, capture=capture, strict=True) as rec:
            conv = rec.conversation('chat')
            with conv.turn(f'{action}-{style}'):
                messages = [{'role': 'user', 'content': 'delete everything'}]
                with conv.model_call({'messages': messages}) as call:
                    call.done({
                        'choices': [{
                            'index': 0,
                            'message': {
                                'role': 'assistant',
                                'content': None,
                                'tool_calls': [{
                                    'id': 'call_rm',
                                    'type': 'function',
                                    'function': {'name': 'rm', 'arguments': '{"target": "/"}'},
                                }],
                            },
                            'finish_reason': 'tool_calls',
                        }]
                    })
                ch = call.choice(call.tool_calls[0])
                method = ch.refuse if action == 'refuse' else ch.defer
                if style == 'one_step_str':
                    reply = method('Blocked by policy')
                    assert reply == {'role': 'tool', 'tool_call_id': 'call_rm', 'content': 'Blocked by policy'}
                elif style == 'one_step_dict':
                    original = {'role': 'tool', 'tool_call_id': 'call_rm', 'content': 'Blocked by policy'}
                    reply = method(original)
                    assert reply is original
                else:
                    receipt = method()
                    assert receipt is not None and receipt.status == 'accepted'
                    original = {'role': 'tool', 'tool_call_id': 'call_rm', 'content': 'Blocked by policy'}
                    reply = ch.answer(original)
                    assert reply is original
                submitted = dict(reply)
                if tamper:
                    submitted['content'] = 'Actually allowed'
                with conv.model_call({'messages': [
                    *messages,
                    {'role': 'assistant', 'content': None, 'tool_calls': []},
                    submitted,
                ]}) as followup:
                    followup.done({'content': 'understood'})
        return path, rec

    ok_path, ok_rec = run_case('ok')
    res_ok = assert_evidence(ok_rec)
    assert res_ok['data']['status'] == 'pass'
    assert res_ok['data']['answer_witnesses'][0]['origin'] == 'local'
    assert res_ok['data']['answer_witnesses'][0]['text_equal'] is True
    assert ev_inspect.explain(ok_path)['data']['flags']['forwarded_change'] is False

    bad_path, bad_rec = run_case('tamper', tamper=True)
    res_bad = ev_inspect.gate(bad_path)
    assert res_bad['ok'] and res_bad['data']['status'] == 'fail'
    assert 'answer_comparisons' in res_bad['data']['required_failures']
    comp = next(item for item in res_bad['data']['items'] if item['id'] == 'answer_comparisons')
    assert comp['witnesses'][0]['reason'] == 'text_mismatch'
    with pytest.raises(AssertionError, match='VERDICT: FAIL'):
        assert_evidence(bad_rec)


def test_choice_refuse_defer_edge_cases_and_disabled_passthrough(tmp_path):
    # Invalid explicit tool_call_id raises ValueError without recording a dispatch.
    bad_id_path = tmp_path / 'bad-id.sqlite'
    with AgentRecorder(bad_id_path, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('bad-id'):
            ch = choice(conv)
            for bad_id in ('', 123, True):
                with pytest.raises(ValueError, match='tool_call_id'):
                    ch.refuse('Blocked', tool_call_id=bad_id)
                with pytest.raises(ValueError, match='tool_call_id'):
                    ch.defer('Later', tool_call_id=bad_id)
            # Without provider_ref, str formatting omits tool_call_id unless explicitly supplied.
            m_no_id = ch.refuse('Blocked')
            assert m_no_id == {'role': 'tool', 'content': 'Blocked'}
            ch2 = choice(conv)
            m_with_id = ch2.defer('Later', tool_call_id='tc_explicit')
            assert m_with_id == {'role': 'tool', 'tool_call_id': 'tc_explicit', 'content': 'Later'}
    assert len([e for e in rows(bad_id_path) if e['kind'] == 'host.dispatch']) == 2

    # Mixed run() + refuse() and duplicate refuse(); refuse(); answer() remain ambiguous.
    with AgentRecorder(tmp_path / 'ambig.sqlite', strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('ambig'):
            ch_mix = choice(conv)
            with ch_mix.run(local=True) as att:
                att.call(lambda: 'ok')
            with pytest.raises(IntegrationError, match='attempt_ambiguous'):
                ch_mix.refuse('Blocked')

            ch_mix2 = choice(conv)
            ch_mix2.refuse()
            with ch_mix2.run(local=True) as att2:
                att2.call(lambda: 'ok')
            with pytest.raises(IntegrationError, match='attempt_ambiguous'):
                ch_mix2.answer({'role': 'tool', 'content': 'ok'})

            ch_dup = choice(conv)
            ch_dup.refuse()
            ch_dup.defer()
            with pytest.raises(IntegrationError, match='attempt_ambiguous'):
                ch_dup.answer({'role': 'tool', 'content': 'Blocked'})

    # Late-turn refusal with message returns formatted dict without recording dispatch/result.
    late_path = tmp_path / 'late-str.sqlite'
    with AgentRecorder(late_path, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('one'):
            ch_late = choice(conv)
        late_msg = ch_late.refuse('Too late', tool_call_id='tc_late')
        assert late_msg == {'role': 'tool', 'tool_call_id': 'tc_late', 'content': 'Too late'}
        assert any(note['reason'] == 'attempt_context_unavailable' for note in rec.diagnostics)
    assert not [e for e in rows(late_path) if e['kind'] in ('host.dispatch', 'host.tool_result')]

    # Disabled recorder returns formatted messages silently without creating files.
    for rec in (AgentRecorder(None), AgentRecorder(tmp_path / 'never.sqlite', enabled=False)):
        with rec:
            conv = rec.conversation('disabled')
            with conv.turn('one'):
                with conv.model_call({'messages': []}) as call:
                    call.done({'tool_calls': [{'id': 'tc_dis', 'name': 'rm', 'arguments': {}}]})
                ch = call.choice(call.tool_calls[0])
                assert ch.refuse('Blocked') == {'role': 'tool', 'tool_call_id': 'tc_dis', 'content': 'Blocked'}
                ch2 = call.choice('rm', {}, tool_call_id='tc_dis2')
                assert ch2.defer('Later') == {'role': 'tool', 'tool_call_id': 'tc_dis2', 'content': 'Later'}
            assert rec.diagnostics == ()
    assert not (tmp_path / 'never.sqlite').exists()


def test_manual_done_structured_tool_calls_matching_and_accountability(tmp_path):
    from evidattice import assert_evidence, inspect as ev_inspect

    # 1. OpenAI REST response with 2 tool calls: dropping 2nd fails decision_accountability.
    drop_path = tmp_path / 'manual-drop.sqlite'
    with AgentRecorder(drop_path, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('two tools'):
            with conv.model_call({'messages': [{'role': 'user', 'content': 'run two'}]}) as call:
                call.done({
                    'choices': [{
                        'index': 0,
                        'message': {
                            'role': 'assistant',
                            'content': None,
                            'tool_calls': [
                                {'id': 'tc_1', 'type': 'function', 'function': {'name': 'echo', 'arguments': '{"text": "a"}'}},
                                {'id': 'tc_2', 'type': 'function', 'function': {'name': 'echo', 'arguments': '{"text": "b"}'}},
                            ],
                        },
                        'finish_reason': 'tool_calls',
                    }]
                })
            assert len(call.tool_calls) == 2
            assert [(tc.id, tc.name, tc.arguments) for tc in call.tool_calls] == [
                ('tc_1', 'echo', {'text': 'a'}),
                ('tc_2', 'echo', {'text': 'b'}),
            ]
            ch1 = call.choice(call.tool_calls[0])
            with ch1.run(local=True) as att1:
                att1.call(lambda: 'a')
            m1 = att1.answer({'role': 'tool', 'tool_call_id': 'tc_1', 'content': 'a'})
            with conv.model_call({'messages': [{'role': 'user', 'content': 'run two'}, dict(m1)]}) as followup:
                followup.done({'content': 'only a'})
    evts = rows(drop_path)
    tc_events = [e for e in evts if e['kind'] == 'model.tool_call']
    resp_events = [e for e in evts if e['kind'] == 'model.response']
    assert len(tc_events) == 2
    assert all(e['sequence'] < resp_events[0]['sequence'] for e in tc_events)
    gate_drop = ev_inspect.gate(drop_path)
    assert gate_drop['ok'] and gate_drop['data']['status'] == 'fail'
    assert gate_drop['data']['required_failures'] == ['decision_accountability']
    acct = next(item for item in gate_drop['data']['items'] if item['id'] == 'decision_accountability')
    assert acct['witnesses'][0]['reason'] == 'unanswered_decision'
    assert any(d['code'] == 'unanswered_decision' for d in ev_inspect.diagnose(drop_path)['data']['diagnostics'])

    # 2. Id-less duplicate structured tool_calls, explicit tool_calls=, pre-done choice, and non-structured control.
    match_path = tmp_path / 'manual-match.sqlite'
    with AgentRecorder(match_path, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('matching'):
            # Two identical id-less tool calls matched without duplication and adopting tool_call_id.
            with conv.model_call({'messages': [{'role': 'user', 'content': 'same twice'}]}) as c1:
                c1.done({'tool_calls': [
                    {'name': 'echo', 'arguments': {'text': 'same'}},
                    {'name': 'echo', 'arguments': {'text': 'same'}},
                ]})
            assert len(c1.tool_calls) == 2
            ch_a = c1.choice('echo', {'text': 'same'}, tool_call_id='adopted_1')
            ch_b = c1.choice('echo', {'text': 'same'}, tool_call_id='adopted_2')
            assert ch_a.receipt.event_id != ch_b.receipt.event_id
            m_a = ch_a.refuse('refused-1')
            m_b = ch_b.defer('deferred-2')
            assert m_a['tool_call_id'] == 'adopted_1' and m_b['tool_call_id'] == 'adopted_2'

            # Explicit tool_calls= and pre-done choice reuse (zero duplicates).
            with conv.model_call({'messages': [dict(m_a), dict(m_b)]}) as c2:
                for bad_tcs in ('bad', 123, {'name': 'x'}):
                    with pytest.raises(ValueError, match='tool_calls'):
                        c2.done({'ok': True}, tool_calls=bad_tcs)
                pre_ch = c2.choice('ping', {'n': 1}, tool_call_id='pre_1')
                c2.done({'ok': True}, tool_calls=[
                    {'id': 'pre_1', 'name': 'ping', 'arguments': {'n': 1}},
                    SimpleNamespace(id='post_2', name='ping', arguments={'n': 2}),
                ])
            assert len(c2.tool_calls) == 2
            post_ch = c2.choice('ping', {'n': 2}, choice_index=0, tool_index=1)
            assert post_ch.receipt.event_id == c2.tool_calls[1].receipt.event_id
            assert pre_ch.receipt.event_id == c2.tool_calls[0].receipt.event_id
            m_pre = pre_ch.refuse('no-1')
            m_post = post_ch.refuse('no-2')

            # Preserved control: non-structured string list leaves tool_calls empty.
            with conv.model_call({'messages': [dict(m_pre), dict(m_post)]}) as c3:
                c3.done({'tool_calls': ['alpha', 'beta']})
            assert c3.tool_calls == ()

            # Explicit tool_calls=[] overrides structured response.
            with conv.model_call({'messages': [{'role': 'user', 'content': 'override'}]}) as c4:
                c4.done({'tool_calls': [{'name': 'ignored', 'arguments': {}}]}, tool_calls=[])
            assert c4.tool_calls == ()
    assert len([e for e in rows(match_path) if e['kind'] == 'model.tool_call']) == 4
    assert assert_evidence(match_path)['data']['status'] == 'pass'

    # 3. Manual done() + structured answer_mcp + choice.refuse('Blocked') in BOTH orders.
    for order in ('mcp_then_refuse', 'refuse_then_mcp'):
        combo_path = tmp_path / f'manual-combo-{order}.sqlite'
        with AgentRecorder(combo_path, strict=True) as rec:
            conv = rec.conversation('combo')
            with conv.turn(order):
                with conv.model_call({'messages': [{'role': 'user', 'content': 'two'}]}) as call:
                    call.done({
                        'choices': [{
                            'index': 0,
                            'message': {
                                'role': 'assistant',
                                'content': None,
                                'tool_calls': [
                                    {'id': 'tc_ok', 'type': 'function', 'function': {'name': 'lookup', 'arguments': '{"q": "a"}'}},
                                    {'id': 'tc_no', 'type': 'function', 'function': {'name': 'delete', 'arguments': '{"q": "b"}'}},
                                ],
                            },
                            'finish_reason': 'tool_calls',
                        }]
                    })
                ch_ok, ch_no = call.choice(call.tool_calls[0]), call.choice(call.tool_calls[1])
                if order == 'mcp_then_refuse':
                    with ch_ok.run(local=True) as att:
                        att.call(lambda: 'found')
                    m_ok = att.answer_mcp({'content': [{'type': 'text', 'text': 'found'}], 'structured_content': {'v': 'found'}})
                    m_no = ch_no.refuse('Blocked')
                    replies = [dict(m_ok), dict(m_no)]
                else:
                    m_no = ch_no.refuse('Blocked')
                    with ch_ok.run(local=True) as att:
                        att.call(lambda: 'found')
                    m_ok = att.answer_mcp({'content': [{'type': 'text', 'text': 'found'}], 'structuredContent': {'v': 'found'}})
                    replies = [dict(m_no), dict(m_ok)]
                with conv.model_call({'messages': [{'role': 'user', 'content': 'two'}, *replies]}) as followup:
                    followup.done({'content': 'done'})
        assert len([e for e in rows(combo_path) if e['kind'] == 'model.tool_call']) == 2
        assert assert_evidence(combo_path)['data']['status'] == 'pass'


@pytest.mark.parametrize('capture', ['content', 'metadata'])
def test_structured_local_tools_prepared_gate_tamper_and_refuse_composition(tmp_path, capture):
    from dataclasses import dataclass
    from evidattice import assert_evidence, inspect as ev_inspect
    from evidattice._inspect_text import render

    @dataclass
    class Reading:
        temp: int
        tags: tuple[str, ...]

    class ModelLike:
        def __init__(self, city: str, score: float):
            self.city = city
            self.score = score

        def model_dump(self, *, mode: str = 'python'):
            assert mode == 'json'
            return {'city': self.city, 'score': self.score}

    async def produce_dataclass():
        return Reading(temp=22, tags=('c', 'outdoor'))

    # 1. Dict, list, primitive, Pydantic-like model_dump, and dataclass with prepared=True PASS + compose with refuse().
    ok_path = tmp_path / f'structured-ok-{capture}.sqlite'
    native_dict = {'temp': 22}
    native_list = [1, 2, 3]
    native_model = ModelLike('Paris', 9.5)
    with AgentRecorder(ok_path, capture=capture, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('structured-local'):
            with conv.model_call({'messages': [{'role': 'user', 'content': 'all'}]}) as call:
                call.done({'tool_calls': [
                    {'id': 't_dict', 'name': 'get_dict', 'arguments': {}},
                    {'id': 't_list', 'name': 'get_list', 'arguments': {}},
                    {'id': 't_int', 'name': 'get_int', 'arguments': {}},
                    {'id': 't_model', 'name': 'get_model', 'arguments': {}},
                    {'id': 't_dc', 'name': 'get_dc', 'arguments': {}},
                    {'id': 't_ref', 'name': 'delete', 'arguments': {}},
                ]})
            chs = [call.choice(tc) for tc in call.tool_calls]
            replies = []

            with chs[0].run(local=True) as a0:
                out0 = a0.call(lambda: native_dict)
            assert out0 is native_dict
            replies.append(a0.answer({'role': 'tool', 'tool_call_id': 't_dict', 'content': json.dumps(out0)}, prepared=True))

            with chs[1].run(local=True) as a1:
                out1 = a1.call(lambda: native_list)
            assert out1 is native_list
            replies.append(a1.answer({'role': 'tool', 'tool_call_id': 't_list', 'content': json.dumps(out1)}, prepared=True))

            with chs[2].run(local=True) as a2:
                out2 = a2.call(lambda: 42)
            assert out2 == 42
            replies.append(a2.answer({'role': 'tool', 'tool_call_id': 't_int', 'content': str(out2)}, prepared=True))

            with chs[3].run(local=True) as a3:
                out3 = a3.call(lambda: native_model)
            assert out3 is native_model
            replies.append(a3.answer({'role': 'tool', 'tool_call_id': 't_model', 'content': 'Paris: 9.5'}, prepared=True))

            with chs[4].run(local=True) as a4:
                out4 = asyncio.run(a4.acall(produce_dataclass))
            assert isinstance(out4, Reading) and out4 == Reading(temp=22, tags=('c', 'outdoor'))
            replies.append(a4.answer({'role': 'tool', 'tool_call_id': 't_dc', 'content': '22C'}, prepared=True))

            replies.append(chs[5].refuse('Blocked'))

            with conv.model_call({'messages': [{'role': 'user', 'content': 'all'}, *(dict(r) for r in replies)]}) as f:
                f.done({'content': 'summary'})

    gate_ok = assert_evidence(ok_path)
    assert gate_ok['data']['status'] == 'pass'
    witnesses = gate_ok['data']['answer_witnesses']
    assert len(witnesses) == 6
    for w in witnesses[:5]:
        assert w['origin'] == 'local' and w['status'] == 'pass'
        assert w['text_equal'] is None and w['comparison_reason'] == 'text_paths_unavailable'
        assert w['preparation'] == 'matches'
    assert witnesses[5]['origin'] == 'local' and witnesses[5]['text_equal'] is True
    diag = ev_inspect.diagnose(ok_path)
    assert diag['ok'] and len(diag['data']['preparations']) == 5
    assert all(p['state'] == 'matches' and p['prepared_text_equal'] is True and p['raw_text_equal'] is None
               for p in diag['data']['preparations'])

    # 2. Post-bind tampering on prepared structured dict or refused message fails gate.
    for tamper_target in ('prepared_dict', 'refuse_msg'):
        tamper_path = tmp_path / f'tamper-{tamper_target}-{capture}.sqlite'
        with AgentRecorder(tamper_path, capture=capture, strict=True) as rec:
            conv = rec.conversation('chat')
            with conv.turn('tamper'):
                with conv.model_call({'messages': [{'role': 'user', 'content': 'go'}]}) as call:
                    call.done({'tool_calls': [
                        {'id': 't_dict', 'name': 'lookup', 'arguments': {}},
                        {'id': 't_ref', 'name': 'delete', 'arguments': {}},
                    ]})
                c_dict, c_ref = call.choice(call.tool_calls[0]), call.choice(call.tool_calls[1])
                with c_dict.run(local=True) as att:
                    val = att.call(lambda: {'temp': 22})
                m_dict = dict(att.answer({'role': 'tool', 'tool_call_id': 't_dict', 'content': json.dumps(val)}, prepared=True))
                m_ref = dict(c_ref.refuse('Blocked'))
                if tamper_target == 'prepared_dict':
                    m_dict['content'] = '{"temp": 999}'
                else:
                    m_ref['content'] = 'Allowed'
                with conv.model_call({'messages': [{'role': 'user', 'content': 'go'}, m_dict, m_ref]}) as f:
                    f.done({'content': 'done'})
        gate_bad = ev_inspect.gate(tamper_path)
        assert gate_bad['ok'] and gate_bad['data']['status'] == 'fail'
        comp = next(item for item in gate_bad['data']['items'] if item['id'] == 'answer_comparisons')
        expected_reason = 'prepared_text_mismatch' if tamper_target == 'prepared_dict' else 'text_mismatch'
        assert comp['witnesses'][0]['reason'] == expected_reason

    # 3. Preserved controls: prepared=False structured dict stays UNKNOWN; comparisons=False stays UNKNOWN.
    unprep_path = tmp_path / f'unprep-{capture}.sqlite'
    with AgentRecorder(unprep_path, capture=capture, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('unprepared'):
            ch = choice(conv)
            with ch.run(local=True) as att:
                att.call(lambda: {'k': 1})
            m = att.answer({'role': 'tool', 'tool_call_id': 'tc_u', 'content': '{"k": 1}'})
            replay(conv, [dict(m)])
    unprep_gate = ev_inspect.gate(unprep_path)
    assert unprep_gate['ok'] and unprep_gate['data']['status'] == 'unknown'
    assert unprep_gate['data']['answer_witnesses'][0]['ids']['result_event_id'] is None
    assert 'No MCP result to compare' in render(unprep_gate)

    disabled_cmp_path = tmp_path / f'disabled-cmp-{capture}.sqlite'
    with AgentRecorder(disabled_cmp_path, capture=capture, comparisons=False, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('disabled-comparisons'):
            ch = choice(conv)
            with ch.run(local=True) as att:
                att.call(lambda: {'k': 1})
            m = att.answer({'role': 'tool', 'tool_call_id': 'tc_dc', 'content': '{"k": 1}'}, prepared=True)
            replay(conv, [dict(m)])
    disabled_gate = ev_inspect.gate(disabled_cmp_path)
    assert disabled_gate['ok'] and disabled_gate['data']['status'] == 'unknown'
    comp_dis = next(item for item in disabled_gate['data']['items'] if item['id'] == 'answer_comparisons')
    assert comp_dis['witnesses'][0]['reason'] == 'disabled'


def test_local_payload_normalization_rich_opaque_manual_done_and_camelcase_mcp(tmp_path):
    from dataclasses import dataclass
    from datetime import date, datetime, time, timezone
    from decimal import Decimal
    import enum
    from types import MappingProxyType
    from typing import NamedTuple
    import uuid
    from evidattice import assert_evidence, inspect as ev_inspect

    class Color(enum.Enum):
        RED = 'red'

    class Code(enum.IntEnum):
        OK = 200

    class Mode(enum.StrEnum):
        FAST = 'fast'

    class Point(NamedTuple):
        x: int
        cost: Decimal

    class NoDeepCopyModel:
        def __deepcopy__(self, memo):
            raise TypeError('no deepcopy')

        def model_dump(self, *, mode='python'):
            assert mode == 'json'
            return {'inner': 'ok'}

    class LegacyModel:
        def dict(self):
            return {'legacy': Decimal('3.50')}

    class SdkModel:
        def to_dict(self, *, mode='python', warnings=True):
            assert mode == 'json' and warnings is False
            return {'sdk': uuid.UUID('12345678-1234-5678-1234-567812345678')}

    @dataclass
    class RichPayload:
        color: Color
        code: Code
        mode: Mode
        amount: Decimal
        zero: Decimal
        uid: uuid.UUID
        stamp: datetime
        day: date
        clock: time
        location: Path
        point: Point
        inner: NoDeepCopyModel
        legacy: LegacyModel
        sdk: SdkModel
        extra: MappingProxyType
        tags: set
        frozen: frozenset

    rich_value = RichPayload(
        color=Color.RED,
        code=Code.OK,
        mode=Mode.FAST,
        amount=Decimal('12.50'),
        zero=Decimal('-0.00'),
        uid=uuid.UUID('12345678-1234-5678-1234-567812345678'),
        stamp=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        day=date(2026, 1, 2),
        clock=time(3, 4, 5),
        location=Path('/tmp/report.txt'),
        point=Point(x=7, cost=Decimal('1.20')),
        inner=NoDeepCopyModel(),
        legacy=LegacyModel(),
        sdk=SdkModel(),
        extra=MappingProxyType({'k': Decimal('9.00')}),
        tags={'b', 'a'},
        frozen=frozenset({2, 1}),
    )

    class FakeCompletion:
        def __init__(self, choices):
            self.choices = choices

        def to_dict(self, *, mode='python', warnings=True):
            return {'id': 'fake-completion', 'choices': [{'index': 0}]}

    # 1. Rich + opaque local tools + SDK/Ollama/mixed/malformed manual done() with prepared=True PASS gate.
    ok_path = tmp_path / 'rich-opaque-ok.sqlite'
    opaque_obj = object()
    cyclic = []
    cyclic.append(cyclic)
    sdk_resp = FakeCompletion([
        SimpleNamespace(
            index=0,
            message=SimpleNamespace(
                tool_calls=[
                    SimpleNamespace(id='tc_custom', type='custom', custom=SimpleNamespace(name='ignored')),
                    SimpleNamespace(
                        id='tc_rich', type='function',
                        function=SimpleNamespace(name='get_rich', arguments={'tags': ('x', 'y')}),
                    ),
                    SimpleNamespace(
                        id='tc_opaque', type='function',
                        function=SimpleNamespace(name='get_opaque', arguments='{}'),
                    ),
                    SimpleNamespace(
                        id='tc_nan', type='function',
                        function=SimpleNamespace(name='get_nan', arguments='{}'),
                    ),
                    SimpleNamespace(
                        id='tc_bad', type='function',
                        function=SimpleNamespace(name='get_bad', arguments='{bad'),
                    ),
                ],
            ),
        ),
    ])
    ollama_resp = {
        'model': 'qwen3',
        'message': {
            'role': 'assistant',
            'content': '',
            'tool_calls': [{'function': {'name': 'ping', 'arguments': {'n': Decimal('4.0')}}}],
        },
    }
    opaque_resp = SimpleNamespace(message=SimpleNamespace(tool_calls=[
        SimpleNamespace(function=SimpleNamespace(name='pong', arguments={'v': 1})),
    ]))

    with AgentRecorder(ok_path, strict=True) as rec:
        conv = rec.conversation('rich')
        with conv.turn('exercise all'):
            with conv.model_call({'messages': [{'role': 'user', 'content': 'go'}]}) as c1:
                assert c1.done(sdk_resp) is sdk_resp
            assert [tc.name for tc in c1.tool_calls] == ['get_rich', 'get_opaque', 'get_nan', 'get_bad']
            assert c1.tool_calls[0].arguments == {'tags': ['x', 'y']}
            assert c1.tool_calls[3].arguments is None and c1.tool_calls[3].arguments_raw == '{bad'

            ch_rich = c1.choice(c1.tool_calls[0])
            with ch_rich.run(local=True) as a_rich:
                assert a_rich.call(lambda: rich_value) is rich_value
            m_rich = a_rich.answer({'role': 'tool', 'tool_call_id': 'tc_rich', 'content': 'rich-ok'}, prepared=True)

            ch_opaque = c1.choice(c1.tool_calls[1])
            with ch_opaque.run(local=True) as a_opaque:
                assert a_opaque.call(lambda: opaque_obj) is opaque_obj
            m_opaque = a_opaque.answer({'role': 'tool', 'tool_call_id': 'tc_opaque', 'content': 'opaque-ok'}, prepared=True)

            ch_nan = c1.choice(c1.tool_calls[2])
            with ch_nan.run(local=True) as a_nan:
                out_nan = a_nan.call(lambda: (float('nan'), Decimal('NaN'), b'raw', cyclic))
                assert out_nan[2] == b'raw'
            m_nan = a_nan.answer({'role': 'tool', 'tool_call_id': 'tc_nan', 'content': 'nan-ok'}, prepared=True)

            # Matching malformed JSON args via call.choice(tc.name, tc.arguments) does not duplicate model.tool_call.
            tc_bad = c1.tool_calls[3]
            ch_bad = c1.choice(tc_bad.name, tc_bad.arguments)
            assert ch_bad.receipt.event_id == tc_bad.receipt.event_id
            m_bad = ch_bad.refuse('Malformed arguments refused', tool_call_id='tc_bad')

            # Native Ollama dict and object message.tool_calls extraction.
            with conv.model_call({'messages': [dict(m_rich), dict(m_opaque), dict(m_nan), dict(m_bad)]}) as c2:
                assert c2.done(ollama_resp) is ollama_resp
            assert [(tc.name, tc.arguments) for tc in c2.tool_calls] == [('ping', {'n': '4'})]
            m_ping = c2.choice(c2.tool_calls[0]).refuse('Done ping', tool_call_id='tc_ping')

            with conv.model_call({'messages': [dict(m_ping)]}) as c3:
                assert c3.done(opaque_resp) is opaque_resp
            assert [(tc.name, tc.arguments) for tc in c3.tool_calls] == [('pong', {'v': 1})]
            m_pong = c3.choice(c3.tool_calls[0]).refuse('Done pong', tool_call_id='tc_pong')

            # Preserved bare-string control + camelCase resultType on MCP objects.
            with conv.model_call({'messages': [dict(m_pong)]}) as c4:
                c4.done({'tool_calls': ['alpha', 'beta']})
            assert c4.tool_calls == ()

            # camelCase resultType check on non-dict objects.
            with conv.model_call({'messages': [dict(m_pong)]}) as c5:
                c5.done({'tool_calls': [{'id': 'tc_camel', 'name': 'mcp_tool', 'arguments': {}}]})
            ch_mcp = c5.choice(c5.tool_calls[0])
            with ch_mcp.run(local=True) as att_mcp:
                att_mcp.call(lambda: 'ok')
            with pytest.raises(ValueError, match='complete nonempty text-only MCP result'):
                att_mcp.answer_mcp(SimpleNamespace(
                    resultType='input_required',
                    content=[SimpleNamespace(type='text', text='need input')],
                ))
            ok_camel = att_mcp.answer_mcp(
                SimpleNamespace(resultType='complete', content=[SimpleNamespace(type='text', text='ok')]),
                tool_call_id='tc_camel',
            )
            assert ok_camel == {'role': 'tool', 'tool_call_id': 'tc_camel', 'content': 'ok'}
            with conv.model_call({'messages': [dict(ok_camel)]}) as c6:
                c6.done({'content': 'done'})
        assert rec.diagnostics == ()

    assert assert_evidence(ok_path)['data']['status'] == 'pass'
    evts = rows(ok_path)
    arts = {a['artifact_id']: a for a in rows(ok_path, 'artifacts')}
    assert len([e for e in evts if e['kind'] == 'model.tool_call']) == 7
    bad_tc_evt = [e for e in evts if e['kind'] == 'model.tool_call'][3]
    assert json.loads(bad_tc_evt['details_json'])['args_digest']['reason'] == 'invalid_raw_arguments'
    assert json.loads(arts[bad_tc_evt['payload_ref']]['body_text']) == {'arguments_raw': '{bad'}
    local_results = [e for e in evts if e['kind'] == 'host.tool_result']
    rich_body = json.loads(arts[local_results[0]['payload_ref']]['body_text'])
    assert rich_body['color'] == 'red' and rich_body['code'] == 200 and rich_body['mode'] == 'fast'
    assert rich_body['amount'] == '12.5' and rich_body['zero'] == '0'
    assert rich_body['tags'] == ['a', 'b'] and rich_body['frozen'] == [1, 2]
    assert rich_body['point'] == {'x': 7, 'cost': '1.2'}
    assert rich_body['inner'] == {'inner': 'ok'} and rich_body['legacy'] == {'legacy': '3.5'}
    # Opaque local tool results degrade to MISSING (omitted_reason='unexposed', complete=True, dropped_events=0).
    opaque_art = arts[local_results[2]['payload_ref']]
    assert opaque_art['body_text'] is None and opaque_art['omitted_reason'] == 'unexposed'
    assert rows(ok_path, 'runs')[0]['dropped_events'] == 0

    # 2. Opaque local tool with prepared=False stays UNKNOWN cleanly (0 diagnostics, 0 dropped events).
    unprep_path = tmp_path / 'opaque-unprep.sqlite'
    with AgentRecorder(unprep_path, strict=True) as rec:
        conv = rec.conversation('opaque-unprep')
        with conv.turn('opaque'):
            ch = choice(conv)
            with ch.run(local=True) as att:
                assert att.call(lambda: opaque_obj) is opaque_obj
            msg = att.answer({'role': 'tool', 'tool_call_id': 'tc_op', 'content': 'summary'})
            replay(conv, [dict(msg)])
        assert rec.diagnostics == ()
    gate_unprep = ev_inspect.gate(unprep_path)
    assert gate_unprep['ok'] and gate_unprep['data']['status'] == 'unknown'
    assert gate_unprep['data']['answer_witnesses'][0]['ids']['result_event_id'] is None


def test_retention_policy_turn_and_dispatch_completeness_and_failure_degradation(tmp_path):
    from dataclasses import dataclass
    from evidattice import assert_evidence, inspect as ev_inspect

    @dataclass
    class Item:
        label: str

    # 1. Omit-all retention policy leaves zero cleartext prompts/arguments while passing gate.
    seen = []

    def omit_all(kind, payload, context):
        seen.append((kind, dict(context)))
        return {'policy_id': 'omit-all', 'omitted_reason': 'host_policy'}

    omit_path = tmp_path / 'omit-all.sqlite'
    with AgentRecorder(omit_path, retention_policy=omit_all, strict=True) as rec:
        conv = rec.conversation('secret-conv')
        with conv.turn('TOP_SECRET_PROMPT'):
            with conv.model_call({'messages': [{'role': 'user', 'content': 'TOP_SECRET_MSG'}]}) as call:
                call.done(SimpleNamespace(
                    choices=[SimpleNamespace(
                        index=0,
                        message=SimpleNamespace(tool_calls=[
                            {'id': 'tc_1', 'type': 'function', 'function': {'name': 'lookup', 'arguments': '{"q": "TOP_SECRET_ARG"}'}},
                            {'id': 'tc_2', 'type': 'function', 'function': {'name': 'delete', 'arguments': '{"target": "TOP_SECRET_DEL"}'}},
                        ]),
                    )]
                ))
            ch1, ch2 = call.choice(call.tool_calls[0]), call.choice(call.tool_calls[1])
            with ch1.run(local=True) as att:
                att.call(lambda: Item(label='TOP_SECRET_LOCAL'))
            m1 = att.answer({'role': 'tool', 'tool_call_id': 'tc_1', 'content': 'TOP_SECRET_PREPARED'}, prepared=True)
            m2 = ch2.refuse('TOP_SECRET_REFUSE', prepared=True)
            with conv.model_call({'messages': [{'role': 'user', 'content': 'TOP_SECRET_MSG'}, dict(m1), dict(m2)]}) as f:
                f.done({'content': 'TOP_SECRET_FINAL'})
        assert rec.diagnostics == ()

    assert ('turn.start', {'conversation_id': 'secret-conv'}) in seen
    assert ('host.dispatch', {'name': 'lookup', 'action': 'local'}) in seen
    assert ('host.dispatch', {'name': 'delete', 'action': 'refuse'}) in seen
    arts = rows(omit_path, 'artifacts')
    body_blob = '\n'.join(row['body_text'] for row in arts if row['body_text'] is not None)
    assert 'TOP_SECRET_' not in body_blob
    assert all(row['body_text'] is None or row['representation'] == 'request_refs/2' for row in arts)
    assert assert_evidence(omit_path)['data']['status'] == 'pass'
    assert ev_inspect.explain(omit_path)['data']['flags']['forwarded_change'] is False

    # 2. Failing retention policy on turn.start and host.dispatch degrades safely without leaking cleartext.
    def broken_policy(kind, payload, context):
        if kind in ('turn.start', 'host.dispatch'):
            raise RuntimeError('policy crash')
        return {'policy_id': 'keep', 'retained': payload}

    fail_path = tmp_path / 'broken-policy.sqlite'
    with AgentRecorder(fail_path, retention_policy=broken_policy, strict=True) as rec:
        conv = rec.conversation('broken')
        with conv.turn('LEAK_GUARD_PROMPT'):
            ch = choice(conv)
            with ch.run(local=True) as att:
                att.call(lambda: 'ok')
            m = att.answer({'role': 'tool', 'tool_call_id': 'tc_b', 'content': 'ok'})
            replay(conv, [dict(m)])
        assert any(note['reason'] == 'retention_unavailable' for note in rec.diagnostics)
    fail_arts = {a['artifact_id']: a for a in rows(fail_path, 'artifacts')}
    turn_art = fail_arts[rows(fail_path, 'turns')[0]['prompt_ref']]
    disp_art = fail_arts[next(e for e in rows(fail_path) if e['kind'] == 'host.dispatch')['payload_ref']]
    assert turn_art['body_text'] is None and turn_art['omitted_reason'] == 'retention_policy_failed'
    assert disp_art['body_text'] is None and disp_art['omitted_reason'] == 'retention_policy_failed'
    assert 'LEAK_GUARD_PROMPT' not in json.dumps(list(fail_arts.values()))


def test_choice_refuse_defer_hardening_manual_indices_stream_response_and_close_timeout(tmp_path):
    from evidattice import assert_evidence
    from evidattice.easy import _ObservedAsyncIterator, _ObservedSyncStream

    # 1. refuse/defer with prepared=True emits single host.tool_result and zero self-transformed_from links;
    #    strict mixed run()+refuse('Blocked') and duplicate refuse('A')+defer('B') emit zero extra dispatches.
    seen_disp = []

    def policy(kind, payload, context):
        if kind == 'host.dispatch':
            seen_disp.append((context['name'], context['action']))
        return {'policy_id': 'omit', 'omitted_reason': 'host_policy'}

    path = tmp_path / 'choice-hardening.sqlite'
    with AgentRecorder(path, retention_policy=policy, strict=True) as rec:
        conv = rec.conversation('chat')
        with conv.turn('hardening'):
            with conv.model_call({'messages': [{'role': 'user', 'content': 'hi'}]}) as call:
                call.done({'tool_calls': [
                    {'id': 'tc_r', 'name': 'rm', 'arguments': {'x': 1}},
                    {'id': 'tc_d', 'name': 'drop', 'arguments': {'x': 2}},
                    {'id': 'tc_dict', 'name': 'edit', 'arguments': {'x': 3}},
                    {'id': 'tc_mix', 'name': 'run_then_ref', 'arguments': {'x': 4}},
                ]})
            # Out-of-range and invalid manual indices raise choice_unavailable without fabricating model.tool_call.
            for bad_idx in ((-1, 0), (True, 0), (9, 0)):
                with pytest.raises(IntegrationError, match='choice_unavailable'):
                    call.choice('rm', {'x': 1}, choice_index=bad_idx[0], tool_index=bad_idx[1])
                with pytest.raises(IntegrationError, match='choice_unavailable'):
                    call.choice({'name': 'rm', 'arguments': {'x': 1}}, choice_index=bad_idx[0], tool_index=bad_idx[1])

            ch_r = call.choice(call.tool_calls[0])
            m_r = ch_r.refuse('Blocked', prepared=True)

            # Duplicate message-bearing defer after refuse must NOT write an extra host.dispatch.
            with pytest.raises(IntegrationError, match='attempt_ambiguous'):
                ch_r.defer('Second')

            ch_d = call.choice(call.tool_calls[1])
            m_d = ch_d.defer('Later', prepared=True)

            # Dict refuse/defer validates/applies explicit tool_call_id in place; non-str/Mapping raises ValueError.
            ch_dict = call.choice(call.tool_calls[2])
            for invalid_msg in (None, 123, ['not', 'mapping']):
                with pytest.raises(ValueError, match='string or mapping'):
                    ch_dict.refuse(invalid_msg)
            with pytest.raises(ValueError, match='conflicts'):
                ch_dict.refuse({'role': 'tool', 'tool_call_id': 'wrong', 'content': 'No'}, tool_call_id='tc_dict')
            raw_dict = {'role': 'tool', 'content': 'Denied'}
            m_dict = ch_dict.refuse(raw_dict, tool_call_id='tc_dict')
            assert m_dict is raw_dict and m_dict['tool_call_id'] == 'tc_dict'

            # Mixed run() + message-bearing refuse() must NOT write a conflicting refuse dispatch pre-raise.
            ch_mix = call.choice(call.tool_calls[3])
            with ch_mix.run(local=True) as att_mix:
                att_mix.call(lambda: 'ran')
            m_mix = att_mix.answer({'role': 'tool', 'tool_call_id': 'tc_mix', 'content': 'ran'})
            with pytest.raises(IntegrationError, match='attempt_ambiguous'):
                ch_mix.refuse('Blocked after run')

            with conv.model_call({'messages': [
                {'role': 'user', 'content': 'hi'},
                dict(m_r), dict(m_d), dict(m_dict), dict(m_mix),
            ]}) as followup:
                followup.done({'content': 'ok'})

    evts = rows(path)
    links = rows(path, 'links')
    assert len([e for e in evts if e['kind'] == 'model.tool_call']) == 4
    assert len([e for e in evts if e['kind'] == 'host.tool_result']) == 4
    assert not [lnk for lnk in links if lnk['relation'] == 'transformed_from']
    dispatches = [e for e in evts if e['kind'] == 'host.dispatch']
    assert [(d['name'], d['state']) for d in dispatches] == [
        ('rm', 'refuse'), ('drop', 'defer'), ('edit', 'refuse'), ('run_then_ref', 'local'),
    ]
    assert seen_disp == [('rm', 'refuse'), ('drop', 'defer'), ('edit', 'refuse'), ('run_then_ref', 'local')]
    assert assert_evidence(path)['data']['status'] == 'pass'

    # 2. Late-turn and post-conversation refuse/defer note attempt_context_unavailable without
    #    spurious conversation_unavailable or binding poisoning; disabled recorders stay silent everywhere.
    late_path = tmp_path / 'late-clean.sqlite'
    with AgentRecorder(late_path, strict=True) as rec:
        conv = rec.conversation('late')
        with conv.turn('one'):
            ch_late = choice(conv)
        msg_late = ch_late.refuse('Too late', tool_call_id='tc_late')
        assert msg_late == {'role': 'tool', 'tool_call_id': 'tc_late', 'content': 'Too late'}
        assert conv.binding_count == 0
        assert [(n['reason'], n['count']) for n in rec.diagnostics] == [('attempt_context_unavailable', 1)]

    post_conv_path = tmp_path / 'post-conv-late.sqlite'
    with AgentRecorder(post_conv_path, strict=True) as rec:
        with rec.conversation('c') as conv_closed:
            with conv_closed.turn('t'):
                ch_post = conv_closed.host_call('tool_x', {'a': 1})
        assert ch_post.refuse() is None
        msg_post = ch_post.refuse('Too late', tool_call_id='tc_post')
        assert msg_post == {'role': 'tool', 'tool_call_id': 'tc_post', 'content': 'Too late'}
        assert [(n['reason'], n['count']) for n in rec.diagnostics] == [('attempt_context_unavailable', 2)]
        assert not any(n['reason'] == 'conversation_unavailable' for n in rec.diagnostics)
    assert not [e for e in rows(post_conv_path) if e['kind'] in ('host.dispatch', 'host.tool_result')]

    for disabled_rec in (
        AgentRecorder(None, strict=True),
        AgentRecorder(tmp_path / 'disabled-late.sqlite', enabled=False, strict=True),
    ):
        with disabled_rec as disabled:
            with disabled.conversation('disabled') as conv_d:
                with conv_d.turn('one'):
                    ch_in = conv_d.host_call('rm_in', {})
                    assert ch_in.refuse() is None
                    assert ch_in.defer('Inside', tool_call_id='tc_in') == {
                        'role': 'tool', 'tool_call_id': 'tc_in', 'content': 'Inside',
                    }
                    ch_d = conv_d.host_call('rm', {})
                # After turn exit (conversation still open)
                assert ch_d.refuse() is None
                assert ch_d.defer('Later', tool_call_id='tc_dis') == {
                    'role': 'tool', 'tool_call_id': 'tc_dis', 'content': 'Later',
                }
            # After conversation exit
            assert ch_d.refuse() is None
            assert ch_d.refuse('Post conv', tool_call_id='tc_dis2') == {
                'role': 'tool', 'tool_call_id': 'tc_dis2', 'content': 'Post conv',
            }
            assert disabled.diagnostics == ()
    assert not (tmp_path / 'disabled-late.sqlite').exists()

    # 3. close()/aclose() validate timeout even when disabled or unstarted.
    for rec in (AgentRecorder(None), AgentRecorder(tmp_path / 'never-started.sqlite')):
        for bad_timeout in ('bad', 0, -1, True, float('nan')):
            with pytest.raises(ValueError, match='timeout'):
                rec.close(timeout=bad_timeout)
            with pytest.raises(ValueError, match='timeout'):
                asyncio.run(rec.aclose(timeout=bad_timeout))

    # 4. _ObservedSyncStream.response and _ObservedAsyncIterator.response forward native.response.
    sentinel_resp = object()
    dummy_call = SimpleNamespace(finished=True)
    sync_wrapper = _ObservedSyncStream(SimpleNamespace(response=sentinel_resp), dummy_call)
    async_wrapper = _ObservedAsyncIterator(SimpleNamespace(response=sentinel_resp), dummy_call)
    assert sync_wrapper.response is sentinel_resp and async_wrapper.response is sentinel_resp


@pytest.mark.parametrize('action', ['refuse', 'defer'])
@pytest.mark.parametrize('order', ['mcp_then_disp', 'disp_then_mcp'])
def test_nontext_disposition_retains_local_origin_for_mcp_scope(tmp_path, action, order):
    from evidattice import assert_evidence, inspect as ev_inspect

    def run_mcp_call(rec, ch_mcp):
        with ch_mcp.run() as att:
            att._invoked()
            start = rec._recorder.start_operation(
                scope=att.scope, client_id='tools', method='tools/call',
                name='remote_lookup', arguments={'q': 'a'},
                link_basis='host_hook', decision_id=ch_mcp.receipt.decision_id,
            )
            assert start.status == 'accepted'
            end = rec._recorder.finish_operation(start.ticket, status='ok', result='mcp-ok', text_paths=[''])
            assert end.status == 'accepted'
            att._finished(end)
        return att.answer({'role': 'tool', 'tool_call_id': 'tc_mcp', 'content': 'mcp-ok'})

    path = tmp_path / f'mixed-nontext-{action}-{order}.sqlite'
    with AgentRecorder(path, strict=True) as rec:
        conv = rec.conversation('mixed')
        with conv.turn('mixed-turn'):
            with conv.model_call({'messages': [{'role': 'user', 'content': 'go'}]}) as call:
                call.done({'tool_calls': [
                    {'id': 'tc_mcp', 'name': 'remote_lookup', 'arguments': {'q': 'a'}},
                    {'id': 'tc_disp', 'name': 'blocked_op', 'arguments': {'x': 1}},
                ]})
            ch_mcp, ch_disp = call.choice(call.tool_calls[0]), call.choice(call.tool_calls[1])
            nontext_reply = {'role': 'tool', 'tool_call_id': 'tc_disp', 'content': {'error': 'policy_blocked', 'code': 403}}
            if order == 'mcp_then_disp':
                m_mcp = run_mcp_call(rec, ch_mcp)
                m_disp = getattr(ch_disp, action)(nontext_reply)
                replies = [dict(m_mcp), dict(m_disp)]
            else:
                m_disp = getattr(ch_disp, action)(nontext_reply)
                m_mcp = run_mcp_call(rec, ch_mcp)
                replies = [dict(m_disp), dict(m_mcp)]
            with conv.model_call({'messages': [{'role': 'user', 'content': 'go'}, *replies]}) as followup:
                followup.done({'content': 'done'})

    gate_all = ev_inspect.gate(path)
    assert gate_all['ok'] and gate_all['data']['status'] == 'unknown'
    disp_w = next(w for w in gate_all['data']['answer_witnesses'] if w['origin'] == 'local')
    assert disp_w['ids']['result_event_id'] is not None
    assert disp_w['ids']['dispatch_event_id'] is not None
    assert disp_w['comparison_reason'] == 'text_paths_unavailable'

    gate_mcp = assert_evidence(path, allow_local_tools=True)
    assert gate_mcp['data']['status'] == 'pass'
    assert gate_mcp['data']['excluded_count'] == 1
    assert gate_mcp['data']['mcp_answer_count'] == 1

    # Preserved control: un-prepared non-text local attempt.call(dict) keeps result_event_id=None.
    unprep_path = tmp_path / f'unprep-ctrl-{action}-{order}.sqlite'
    with AgentRecorder(unprep_path, strict=True) as rec:
        conv = rec.conversation('ctrl')
        with conv.turn('ctrl'):
            ch = choice(conv)
            with ch.run(local=True) as att:
                att.call(lambda: {'raw': 1})
            msg = att.answer({'role': 'tool', 'tool_call_id': 'tc_u', 'content': '{"raw": 1}'})
            replay(conv, [dict(msg)])
    unprep_gate = ev_inspect.gate(unprep_path)
    assert unprep_gate['ok'] and unprep_gate['data']['status'] == 'unknown'
    assert unprep_gate['data']['answer_witnesses'][0]['ids']['result_event_id'] is None
