"""End-to-end native file, launch evidence, retention, and project isolation cases."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path

import pytest

from cli.services.agent_history_cleanup import HistoryManager
from provider_backends.deepseek.native_log import deepseek_project_root
from project.identity_store import ensure_project_identity
from storage.paths import PathLayout
from test_agent_history_cleanup import NOW, _MutableClock, _write_json, _write_plain_at, build_trusted_codex_history_fixture
from test_history_gemini import _hash_dir, _write_chat
from test_history_projects import _start_ui, _stop_ui, _json, _post, _PROJECTS, _PREVIEW, _CLEANUP
from test_history_wire import _agy_rows, _grok_rows, _kimi_rows


def _native_files(root: Path, provider: str, now=NOW, *, agent='agent1'):
    (root / '.ccb').mkdir(exist_ok=True, parents=True)
    identity = ensure_project_identity(root)
    layout = PathLayout(root)
    state = layout.agent_provider_state_dir(agent, provider)
    runtime = layout.agent_provider_runtime_dir(agent, provider)
    home = state / 'home'
    launch = 'ccb-launch-42'
    data = {'agent_name': agent, 'provider': provider, 'ccb_project_id': identity.project_id,
            'project_root': str(root), 'work_dir': str(root), 'runtime_dir': str(runtime),
            'start_cmd': provider, 'ccb_session_id': launch}
    files = {}
    for label, days in [('first', 120), ('bound', 110), ('middle', 50), ('latest', 23)]:
        sid = f'sid-{label}'
        stamp = (now - timedelta(days=days)).isoformat()
        if provider == 'gemini':
            folder = _hash_dir(layout, agent, root, root.name)
            files[label] = _write_chat(folder, f'session-{label}.json', session_id=sid, age_days=days, now=now)
            continue
        if provider in ('omp', 'pi'):
            path = state / 'sessions' / f'{sid}.jsonl'
            data[f'{provider}_session_dir'] = str(path.parent)
            rows = [{'type': 'session', 'version': 3, 'id': sid, 'cwd': str(root), 'timestamp': stamp},
                    {'type': 'message', 'id': 'a1b2c3d4', 'parentId': None, 'timestamp': stamp,
                     'message': {'role': 'user', 'content': [{'type': 'text', 'text': 'private-prompt'}],
                                 'timestamp': int((now - timedelta(days=days)).timestamp() * 1000)}}]
        elif provider == 'kimi':
            folder = home / '.kimi'
            path = folder / 'sessions' / hashlib.md5(str(root).encode()).hexdigest() / sid / 'wire.jsonl'
            data['kimi_share_dir'] = str(folder)
            rows = _kimi_rows()
            for row in rows:
                row['timestamp'] = stamp
        elif provider == 'deepseek':
            data.update(deepseek_home=str(home), workspace_path=str(root))
            path = deepseek_project_root(root, home=home) / f'{sid}.jsonl'
            rows = [{'id': 'u1', 'role': 'user', 'content': 'private-prompt', 'timestamp': stamp},
                    {'id': 'a1', 'role': 'assistant', 'content': 'reply', 'timestamp': stamp}]
            if label == 'bound':
                _write_json(path.parent / 'sessions-index.json', {'sessions': [{'id': sid, 'status': 'completed'}]})
        elif provider == 'droid':
            path = home / '.factory/sessions' / f'{sid}.jsonl'
            rows = [{'type': 'session_start', 'cwd': str(root), 'id': sid},
                    {'type': 'user', 'content': [{'type': 'text', 'text': 'private-prompt'}], 'timestamp': stamp},
                    {'type': 'assistant', 'content': [{'type': 'text', 'text': 'reply'}], 'timestamp': stamp}]
        elif provider == 'grok':
            data.update(grok_home=str(home), grok_session_id=launch, start_cmd='grok --session-id sid-bound')
            path = home / '.grok/sessions/repo' / sid / 'updates.jsonl'
            rows = _grok_rows(sid)
            rows[1]['_meta']['timestamp'] = stamp
        elif provider == 'agy':
            data['start_cmd'] = 'agy --conversation sid-bound'
            path = runtime / 'home/.gemini/antigravity-cli/brain' / sid / '.system_generated/logs/transcript.jsonl'
            rows = _agy_rows()
            for row in rows:
                row['created_at'] = stamp
        else:
            raise AssertionError(provider)
        files[label] = _write_plain_at(path, text=''.join(json.dumps(row) + '\n' for row in rows),
                                       age_days=days, now=now)
    if provider not in ('grok', 'agy', 'deepseek'):
        data.update({f'{provider}_session_id': 'sid-bound', f'{provider}_session_path': str(files['bound'])})
    files['control'] = _write_json(layout.ccb_dir / f'.{provider}-{agent}-session', data)
    return files


def _ids(review):
    return [row['id'] for row in review['candidates']]


@pytest.mark.parametrize('provider', ['omp', 'pi', 'gemini', 'kimi', 'grok', 'agy', 'deepseek', 'droid'])
def test_native_only_agent_retains_latest_and_explicit_recovery(tmp_path, provider):
    root = tmp_path / 'project'
    files = _native_files(root, provider)
    manager = HistoryManager(root, clock=_MutableClock())
    assert manager.scan()['available_providers'] == [provider]
    count = manager.preview('agent1', 0, mode='count', keep_last=2)
    assert [row['provider'] for row in count['candidates']] == [provider]
    assert manager.cleanup(count['preview_id'], _ids(count))['deleted_count'] == 1
    assert not files['first'].exists() and files['middle'].exists()
    age = manager.preview('agent1', 7, mode='age', provider=provider)
    assert not age['latest_included'] and age['retained_count'] == 2
    assert manager.cleanup(age['preview_id'], _ids(age))['deleted_count'] == 1
    assert not files['middle'].exists() and files['latest'].exists()
    clear = manager.preview('agent1', 0, mode='clear_all', keep_last=0)
    if provider in ('grok', 'agy', 'deepseek'):
        assert not _ids(clear) and files['latest'].exists()
    else:
        assert clear['latest_included']
        assert manager.cleanup(clear['preview_id'], _ids(clear), confirm_clear_all=True)['deleted_count'] == 1
        assert not files['latest'].exists()
    assert files['bound'].exists() and files['control'].exists()


@pytest.mark.parametrize('provider', ['omp', 'pi'])
def test_completion_observation_pins_both_bindings_and_invalidates_preview(tmp_path, provider):
    files = _native_files(tmp_path, provider)
    control = json.loads(files['control'].read_text())
    launch = control['ccb_session_id']
    token = hashlib.sha256(launch.encode()).hexdigest()[:16]
    log = Path(control['runtime_dir']) / 'completion' / f'{provider}-pane-{token}.events.jsonl'
    control[f'{provider}_completion_event_log'] = str(log)
    _write_json(files['control'], control)
    event = {'schema_version': 1, 'type': 'native_session', 'actor': 'agent1', 'runtime_instance_id': 'runtime',
             'launch_session_id': launch, f'{provider}_session_path': str(files['middle']),
             f'{provider}_session_id': 'sid-middle'}
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps(event) + '\n')
    manager = HistoryManager(tmp_path, clock=_MutableClock())
    review = manager.preview('agent1', 7)
    assert len(_ids(review)) == 1 and review['retained_count'] == 3
    log.write_text(json.dumps({**event, 'runtime_instance_id': 'different'}) + '\n')
    with pytest.raises(RuntimeError, match='preview_preflight_changed'):
        manager.cleanup(review['preview_id'], _ids(review))
    assert all(path.exists() for path in files.values())
    review = manager.preview('agent1', 7)
    manager.cleanup(review['preview_id'], _ids(review))
    assert not files['first'].exists() and all(files[k].exists() for k in ('middle', 'bound', 'latest'))
    log.write_text(json.dumps({**event, 'launch_session_id': 'foreign'}) + '\n')
    with pytest.raises(RuntimeError, match='native_session_unverifiable'):
        manager.preview('agent1', 7)


@pytest.mark.parametrize('change', ['marker', 'binding', 'body', 'hardlink', 'symlink', 'duplicate_key', 'expired'])
def test_native_drift_refuses_entire_batch_and_consumes_token(tmp_path, change):
    files = _native_files(tmp_path, 'gemini')
    clock = _MutableClock()
    manager = HistoryManager(tmp_path, clock=clock)
    review = manager.preview('agent1', 7)
    assert len(_ids(review)) == 2
    target = files['middle']
    if change == 'marker':
        (target.parents[1] / '.project_root').write_text(str(tmp_path) + '\n')
    elif change == 'binding':
        data = json.loads(files['control'].read_text())
        _write_json(files['control'], {**data, 'gemini_session_id': 'sid-first'})
    elif change == 'hardlink':
        os.link(target, tmp_path / 'elsewhere')
    elif change == 'symlink':
        target.rename(tmp_path / 'elsewhere')
        target.symlink_to(tmp_path / 'elsewhere')
    elif change == 'duplicate_key':
        target.write_text('{"sessionId":"duplicate",' + target.read_text()[1:])
    elif change == 'expired':
        clock.advance(seconds=121)
    else:
        target.write_text(target.read_text().replace('history-marker', 'edited-content'))
    with pytest.raises(RuntimeError):
        manager.cleanup(review['preview_id'], _ids(review))
    assert all(path.exists() for path in files.values())
    with pytest.raises(RuntimeError, match='preview_not_found'):
        manager.cleanup(review['preview_id'], _ids(review))


def test_multi_project_native_http_and_partial_provider_coverage(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    current, remote = tmp_path / 'here', tmp_path / 'there'
    untouched = _native_files(current, 'omp', now)
    codex = build_trusted_codex_history_fixture(remote, now=now)
    groups = [_native_files(remote, provider, now) for provider in ('omp', 'gemini')]
    invalid = _native_files(remote, 'pi', now)
    invalid['first'].write_text('{}\n')
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', str(remote))
    handle, thread = _start_ui(current)
    try:
        status, catalog = _json(handle.url, _PROJECTS)
        assert status == 200
        key = next(row['key'] for row in catalog['projects'] if row['label'] == 'there')
        policy = {'project': key, 'agent': 'agent1', 'mode': 'age', 'keep_last': 1, 'retention_days': 7, 'provider': 'all'}
        status, review = _post(handle.url, _PREVIEW, policy)
        assert status == 200 and not review['latest_included']
        assert str(tmp_path) not in json.dumps(review) and 'private-prompt' not in json.dumps(review)
        assert review['provider_summary']['pi'] == {'unverified_count': 4, 'blocked_reason': 'native_session_unverifiable'}
        assert sorted(item['provider'] for item in review['candidates']) == ['codex', 'gemini', 'gemini', 'omp', 'omp']
        select = {'preview_id': review['preview_id'], 'ids': _ids(review)}
        assert _post(handle.url, _CLEANUP, {'project': 'current', **select})[0] != 200
        status, result = _post(handle.url, _CLEANUP, {'project': key, **select})
        assert status == 200 and result['deleted_count'] == 5
        assert not codex['old_primary'].exists() and codex['bound'].exists() and codex['recent'].exists()
        for group in groups:
            assert group['latest'].exists() and group['bound'].exists()
            assert not group['first'].exists() and not group['middle'].exists()
        assert all(path.exists() for path in (*invalid.values(), *untouched.values()))
    finally:
        _stop_ui(handle, thread)


@pytest.mark.parametrize('provider', ['omp', 'gemini', 'kimi'])
def test_housekeeping_cannot_displace_latest_real_conversation(tmp_path, provider):
    files = _native_files(tmp_path, provider)
    touched = files['middle']
    if provider == 'gemini':
        data = json.loads(touched.read_text())
        data['lastUpdated'] = NOW.isoformat()
        _write_json(touched, data)
    else:
        event = {'type': 'session_info' if provider == 'omp' else 'StatusUpdate', 'timestamp': NOW.isoformat()}
        with touched.open('a') as stream:
            stream.write(json.dumps(event) + '\n')
    os.utime(touched, (NOW.timestamp(), NOW.timestamp()))
    manager = HistoryManager(tmp_path, clock=_MutableClock())
    review = manager.preview('agent1', 7)
    assert manager.cleanup(review['preview_id'], _ids(review))['deleted_count'] == 1
    assert not files['first'].exists() and files['latest'].exists() and touched.exists()


@pytest.mark.parametrize('provider', ['agy', 'grok', 'deepseek'])
def test_foreign_launch_directory_cannot_authorize_cleanup(tmp_path, provider):
    files = _native_files(tmp_path / 'local', provider)
    control = json.loads(files['control'].read_text())
    _write_json(files['control'], {**control, 'work_dir': str(tmp_path / 'foreign')})
    with pytest.raises(RuntimeError, match='missing_session_binding'):
        HistoryManager(tmp_path / 'local', clock=_MutableClock()).preview('agent1', 7)
    assert all(path.exists() for path in files.values())


def test_kimi_workspace_and_multi_agent_wires(tmp_path):
    files = _native_files(tmp_path, 'kimi')
    workspace = tmp_path / '.ccb/workspaces/agent1'
    workspace.mkdir(parents=True)
    old = files['first'].parents[1]
    new = old.with_name(hashlib.md5(str(workspace).encode()).hexdigest())
    old.rename(new)
    data = json.loads(files['control'].read_text())
    _write_json(files['control'], {**data, 'work_dir': str(workspace), 'workspace_path': str(workspace),
                                   'kimi_session_work_dir_norm': str(workspace),
                                   'kimi_session_path': str(new / 'sid-bound/wire.jsonl')})
    bucket = f'wd_agent1_{hashlib.sha256(str(workspace).encode()).hexdigest()[:12]}'
    agents = new.parents[2] / '.kimi-code/sessions' / bucket / 'sid-shared/agents'
    for name in ('a', 'b'):
        _write_plain_at(agents / name / 'wire.jsonl', text=(new / 'sid-first/wire.jsonl').read_text(), age_days=120)
    manager = HistoryManager(tmp_path, clock=_MutableClock())
    review = manager.preview('agent1', 7)
    assert review['provider_summary']['kimi']['protected_count'] == 3
    assert manager.cleanup(review['preview_id'], _ids(review))['deleted_count'] == 2
    assert not (new / 'sid-first/wire.jsonl').exists()
    assert all((agents / name / 'wire.jsonl').exists() for name in ('a', 'b'))


def test_deepseek_index_protects_parent_even_without_child_transcript(tmp_path):
    files = _native_files(tmp_path, 'deepseek')
    index = files['first'].parent / 'sessions-index.json'
    _write_json(index, {'sessions': [{'sessionId': 'sid-bound'},
                                     {'id': 'gone', 'forkedFrom': {'sessionId': 'sid-first'}}]})
    manager = HistoryManager(tmp_path, clock=_MutableClock())
    review = manager.preview('agent1', 7)
    assert manager.cleanup(review['preview_id'], _ids(review))['deleted_count'] == 1
    assert not files['middle'].exists()
    assert all(files[key].exists() for key in ('first', 'bound', 'latest'))
    _write_json(index, {'sessions': [{'session_id': 'sid-first', 'id': 'other'}]})
    with pytest.raises(RuntimeError, match='native_session_unverifiable'):
        manager.preview('agent1', 7)
