"""Kimi, Grok and Agy native transcript parsing: parser units and the public manager."""
from __future__ import annotations

from datetime import timedelta
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.services.history_native import json_rows
from cli.services.history_wire import parse
from provider_backends.kimi.native_log import kimi_code_project_dirname, kimi_project_hash
from storage.paths import PathLayout
from test_agent_history_cleanup import (
    NOW, HistoryManager, _assert_no_path_leak, _MutableClock, build_trusted_codex_history_fixture,
)

MARKER = 'wire-marker'


def _stamp(age_days: float) -> str:
    return (NOW - timedelta(days=age_days)).isoformat()


def _near(activity_ns: int | None, age_days: float) -> bool:
    assert activity_ns is not None
    return abs(activity_ns / 1e9 - (NOW - timedelta(days=age_days)).timestamp()) < 1


def _write_rows(path: Path, rows: list[dict[str, object]], age_days: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    modified = (NOW - timedelta(days=age_days)).timestamp()
    os.utime(path, (modified, modified))
    return path


def _ctx(
    path: Path, layout: PathLayout, project_root: Path, provider: str, binding: dict | None = None,
    state_dir: Path | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        item=SimpleNamespace(path=path, provider=provider),
        project_root=project_root,
        state_dir=state_dir or layout.agent_provider_state_dir('agent1', provider),
        binding=binding or {},
        rows=lambda: json_rows(path.read_bytes()),
    )


def _home(layout: PathLayout, provider: str, *, runtime: bool = False) -> Path:
    directory = (
        layout.agent_provider_runtime_dir('agent1', provider) if runtime
        else layout.agent_provider_state_dir('agent1', provider)
    )
    return directory / 'home'


# --- Kimi ---------------------------------------------------------------------

def _kimi_rows(age_days: float, *, nested: bool, prompts: bool = True) -> list[dict[str, object]]:
    if nested:
        rows: list[dict[str, object]] = [
            {'timestamp': _stamp(age_days - 4), 'message': {'type': 'StatusUpdate', 'payload': {}}},
        ]
        if prompts:
            rows.append({'timestamp': _stamp(age_days - 3), 'message': {
                'type': 'TurnBegin', 'payload': {'user_input': [{'text': MARKER}]}}})
        rows += [
            {'timestamp': _stamp(age_days - 2), 'message': {'type': 'ContentPart', 'payload': {'text': 'reply'}}},
            {'timestamp': _stamp(age_days), 'message': {'type': 'StatusUpdate', 'payload': {'message_id': 'm1'}}},
        ]
        return rows
    rows = [{'type': 'turn.started', 'time': _stamp(age_days - 4)}]
    if prompts:
        rows.append({'type': 'turn.prompt', 'time': _stamp(age_days - 3), 'input': [{'text': MARKER}]})
    rows += [
        {'type': 'context.append_message', 'time': _stamp(age_days - 2),
         'message': {'role': 'assistant', 'content': 'r'}},
        {'type': 'turn.ended', 'time': _stamp(age_days - 1), 'reason': 'completed'},
    ]
    return rows


def _kimi_wire(
    layout: PathLayout, store: str, project: Path, session_id: str, age_days: float, *,
    agent: str = 'agent-a', prompts: bool = True,
) -> Path:
    if store == 'code':
        directory = (
            _home(layout, 'kimi') / '.kimi-code' / 'sessions' / kimi_code_project_dirname(project)
            / session_id / 'agents' / agent
        )
    else:
        directory = _home(layout, 'kimi') / '.kimi' / 'sessions' / kimi_project_hash(project) / session_id
    return _write_rows(
        directory / 'wire.jsonl', _kimi_rows(age_days, nested=store != 'code', prompts=prompts), age_days,
    )


@pytest.mark.parametrize('store', ['share', 'code'])
def test_kimi_parse_returns_identity_with_activity_apart_from_conversation_time(tmp_path: Path, store: str) -> None:
    layout = PathLayout(tmp_path / 'repo')
    path = _kimi_wire(layout, store, tmp_path / 'repo', 'sess-1', 60)
    session = parse(_ctx(path, layout, tmp_path / 'repo', 'kimi'))
    assert session.session_id == 'sess-1'
    assert session.protected is False
    assert session.parents == ()
    assert _near(session.message_ns, {'share': 62, 'code': 61}[store])
    assert _near(session.activity_ns, {'share': 60, 'code': 61}[store])


@pytest.mark.parametrize('store', ['share', 'code'])
def test_kimi_parse_rejects_unverifiable_transcripts(tmp_path: Path, store: str) -> None:
    layout = PathLayout(tmp_path / 'repo')
    path = _kimi_wire(layout, store, tmp_path / 'repo', 'sess-1', 60)

    def event_of(row: dict[str, object]) -> dict[str, object]:
        return row['message'] if store == 'share' else row  # type: ignore[return-value]

    def drop_type(row: dict[str, object]) -> None:
        event_of(row).pop('type')

    def bad_type(row: dict[str, object]) -> None:
        event_of(row).update(type=7)

    def bad_time(row: dict[str, object]) -> None:
        row.update(timestamp='yesterday')

    for mutate, reason in ((drop_type, 'kimi_event_type'), (bad_type, 'kimi_event_type'), (bad_time, 'timestamp')):
        rows = _kimi_rows(60, nested=store == 'share')
        mutate(rows[1])
        _write_rows(path, rows, 60)
        with pytest.raises(ValueError, match=reason):
            parse(_ctx(path, layout, tmp_path / 'repo', 'kimi'))


def test_kimi_parse_rejects_unexpected_path_shapes(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    project = tmp_path / 'repo'
    rows = _kimi_rows(60, nested=True)
    hashed = kimi_project_hash(project)
    share = _home(layout, 'kimi') / '.kimi' / 'sessions'
    for path in (
        share / hashed / 'sess-1' / 'agents' / 'wire.jsonl',
        share / hashed / 'sess-1' / 'extra' / 'wire.jsonl',
        share / hashed / 'sess-1' / 'log.jsonl',
        layout.agent_provider_state_dir('agent1', 'kimi') / 'sessions' / hashed / 'sess-1' / 'wire.jsonl',
    ):
        _write_rows(path, rows, 60)
        with pytest.raises(ValueError, match='kimi_transcript_path_shape'):
            parse(_ctx(path, layout, project, 'kimi'))


def test_kimi_parse_requires_the_project_directory_to_derive_from_the_project(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    workspace = tmp_path / 'workspace-agent1'
    for store in ('share', 'code'):
        path = _kimi_wire(layout, store, workspace / 'pkg', 'sess-w', 60)
        with pytest.raises(ValueError, match='kimi_project_mismatch'):
            parse(_ctx(path, layout, tmp_path / 'repo', 'kimi'))
        with pytest.raises(ValueError, match='unverified working directory'):
            parse(_ctx(path, layout, tmp_path / 'repo', 'kimi', {'work_dir': str(workspace)}))
        binding = {'project_root': str(tmp_path / 'repo'), 'workspace_path': str(workspace), 'work_dir': str(workspace)}
        assert parse(_ctx(path, layout, tmp_path / 'repo', 'kimi', binding)).session_id == 'sess-w'
    foreign = _kimi_wire(layout, 'share', tmp_path / 'someone-else', 'sess-1', 60)
    with pytest.raises(ValueError, match='kimi_project_mismatch'):
        parse(_ctx(foreign, layout, tmp_path / 'repo', 'kimi'))


@pytest.mark.parametrize('store', ['share', 'code'])
def test_kimi_parse_protects_sessions_without_a_user_prompt(tmp_path: Path, store: str) -> None:
    layout = PathLayout(tmp_path / 'repo')
    path = _kimi_wire(layout, store, tmp_path / 'repo', 'sess-1', 60, prompts=False)
    session = parse(_ctx(path, layout, tmp_path / 'repo', 'kimi'))
    assert session.protected is True
    assert session.activity_ns is None
    assert session.message_ns is None


def test_kimi_parse_binds_the_transcript_at_the_recorded_path_only(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    bound = _kimi_wire(layout, 'share', tmp_path / 'repo', 'sess-1', 60)
    binding = {'kimi_session_path': str(bound), 'kimi_session_id': 'sess-other'}
    with pytest.raises(ValueError, match='kimi_bound_session_mismatch'):
        parse(_ctx(bound, layout, tmp_path / 'repo', 'kimi', binding))
    other = _kimi_wire(layout, 'share', tmp_path / 'repo', 'sess-2', 30)
    assert parse(_ctx(other, layout, tmp_path / 'repo', 'kimi', binding)).session_id == 'sess-2'


# --- Grok ---------------------------------------------------------------------

def _grok_rows(session_id: str = 'grok-sess-1', *, stamps: bool = False) -> list[dict[str, object]]:
    def update(kind: str, text: str | None = None, **extra: object) -> dict[str, object]:
        chunk = {} if text is None else {'content': {'type': 'text', 'text': text}}
        return {'sessionUpdate': kind, **chunk, **extra}

    def event(method: str, kind: str, text: str | None = None, **extra: object) -> dict[str, object]:
        row: dict[str, object] = {'method': method, 'params': {'sessionId': session_id, 'update': update(kind, text, **extra)}}
        return row

    user = event('session/update', 'user_message_chunk', MARKER)
    agent = event('_x.ai/session/update', 'agent_message_chunk', 'reply')
    done = event('session/update', 'turn_completed', prompt_id='p1', stop_reason='end_turn')
    if stamps:
        user['timestamp'], agent['timestamp'] = _stamp(61), _stamp(60)
    return [user, agent, done]


def _grok_updates(
    layout: PathLayout, session_id: str, age_days: float, *, rows: list[dict[str, object]] | None = None,
    directory: str | None = None,
) -> Path:
    path = _home(layout, 'grok') / '.grok' / 'sessions' / 'repo' / (directory or session_id) / 'updates.jsonl'
    return _write_rows(path, _grok_rows(session_id) if rows is None else rows, age_days)


def test_grok_parse_returns_the_advertised_session_without_inventing_activity(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    path = _grok_updates(layout, 'grok-sess-1', 60, directory='renamed-dir')
    session = parse(_ctx(path, layout, tmp_path / 'repo', 'grok'))
    assert session.session_id == 'grok-sess-1'
    assert session.protected is False
    assert session.parents == ()
    assert session.activity_ns is None
    assert session.message_ns is None


def test_grok_parse_uses_event_timestamps_when_present(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    path = _grok_updates(layout, 'grok-sess-1', 60, rows=_grok_rows(stamps=True))
    session = parse(_ctx(path, layout, tmp_path / 'repo', 'grok'))
    assert _near(session.message_ns, 60)
    assert _near(session.activity_ns, 60)


def test_grok_parse_rejects_unverifiable_transcripts(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    path = _grok_updates(layout, 'grok-sess-1', 60)

    def no_identity(rows: list[dict[str, object]]) -> None:
        rows[0]['params'].pop('sessionId')

    def two_identities(rows: list[dict[str, object]]) -> None:
        rows[1]['params']['sessionId'] = 'grok-sess-2'

    def other_method(rows: list[dict[str, object]]) -> None:
        rows[2]['method'] = 'session/start'

    def no_update(rows: list[dict[str, object]]) -> None:
        rows[2]['params']['update'] = 'done'

    def no_params(rows: list[dict[str, object]]) -> None:
        rows[0].pop('params')

    def bad_time(rows: list[dict[str, object]]) -> None:
        rows[0]['timestamp'] = 'yesterday'

    for mutate, reason in (
        (no_identity, 'grok_session_id'), (two_identities, 'grok_session_identity'),
        (other_method, 'grok_event_shape'), (no_update, 'grok_event_shape'),
        (no_params, 'grok_event_shape'), (bad_time, 'timestamp'),
    ):
        rows = _grok_rows()
        mutate(rows)
        _write_rows(path, rows, 60)
        with pytest.raises(ValueError, match=reason):
            parse(_ctx(path, layout, tmp_path / 'repo', 'grok'))


def test_grok_parse_rejects_unexpected_path_shapes(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    rows = _grok_rows()
    for path in (
        _home(layout, 'grok') / '.grok' / 'updates.jsonl',
        _home(layout, 'grok') / '.grok' / 'sessions' / 'updates.jsonl',
    ):
        _write_rows(path, rows, 60)
        with pytest.raises(ValueError, match='grok_transcript_path_shape'):
            parse(_ctx(path, layout, tmp_path / 'repo', 'grok'))


def test_grok_parse_protects_updates_without_a_user_message_and_rejects_empty_files(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    rows = _grok_rows()
    path = _grok_updates(layout, 'grok-sess-1', 60, rows=rows[1:])
    session = parse(_ctx(path, layout, tmp_path / 'repo', 'grok'))
    assert session.session_id == 'grok-sess-1'
    assert session.protected is True
    assert session.activity_ns is None
    path = _grok_updates(layout, 'grok-sess-1', 60, rows=[])
    with pytest.raises(ValueError, match='grok_transcript_empty'):
        parse(_ctx(path, layout, tmp_path / 'repo', 'grok'))


# --- Agy ----------------------------------------------------------------------

def _agy_rows(age_days: float, *, prompts: bool = True) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    if prompts:
        rows.append({'step_index': 1, 'source': 'USER_EXPLICIT', 'type': 'USER_INPUT', 'status': 'DONE',
                     'created_at': _stamp(age_days), 'content': f'CCB_REQ_ID: job-1\n{MARKER}'})
    rows += [
        {'step_index': 2, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'DONE',
         'created_at': _stamp(age_days - 1), 'content': [{'text': 'reply'}]},
        {'step_index': 3, 'source': 'MODEL', 'type': 'PLANNER_RESPONSE', 'status': 'RUNNING',
         'created_at': _stamp(age_days - 2), 'content': [{'text': 'partial'}]},
    ]
    return rows


def _agy_transcript(
    home: Path, conversation: str, age_days: float, *, rows: list[dict[str, object]] | None = None,
    name: str = 'transcript.jsonl',
) -> Path:
    path = home / '.gemini' / 'antigravity-cli' / 'brain' / conversation / '.system_generated' / 'logs' / name
    return _write_rows(path, _agy_rows(age_days) if rows is None else rows, age_days)


@pytest.mark.parametrize('runtime', [False, True])
def test_agy_parse_returns_the_conversation_with_activity_apart_from_conversation_time(
    tmp_path: Path, runtime: bool,
) -> None:
    layout = PathLayout(tmp_path / 'repo')
    path = _agy_transcript(_home(layout, 'agy', runtime=runtime), 'conv-1', 60, name='transcript-1.jsonl')
    state_dir = (
        layout.agent_provider_runtime_dir('agent1', 'agy') if runtime
        else layout.agent_provider_state_dir('agent1', 'agy')
    )
    session = parse(_ctx(path, layout, tmp_path / 'repo', 'agy', state_dir=state_dir))
    assert session.session_id == 'conv-1'
    assert session.protected is False
    assert session.parents == ()
    assert _near(session.message_ns, 59)
    assert _near(session.activity_ns, 58)


def test_agy_parse_rejects_unverifiable_transcripts(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    path = _agy_transcript(_home(layout, 'agy'), 'conv-1', 60)

    def bad_time(rows: list[dict[str, object]]) -> None:
        rows[0]['created_at'] = 'yesterday'

    def no_source(rows: list[dict[str, object]]) -> None:
        rows[0].pop('source')

    def no_type(rows: list[dict[str, object]]) -> None:
        rows[1].pop('type')

    for mutate, reason in ((bad_time, 'timestamp'), (no_source, 'agy_event_shape'), (no_type, 'agy_event_shape')):
        rows = _agy_rows(60)
        mutate(rows)
        _write_rows(path, rows, 60)
        with pytest.raises(ValueError, match=reason):
            parse(_ctx(path, layout, tmp_path / 'repo', 'agy'))


def test_agy_parse_protects_sessions_without_a_user_prompt(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    path = _agy_transcript(_home(layout, 'agy'), 'conv-1', 60, rows=_agy_rows(60, prompts=False))
    session = parse(_ctx(path, layout, tmp_path / 'repo', 'agy'))
    assert session.session_id == 'conv-1'
    assert session.protected is True
    assert session.activity_ns is None


def test_agy_parse_keeps_transcript_named_files_outside_conversations_unread(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    home = _home(layout, 'agy')
    for path in (
        home / '.system_generated' / 'logs' / 'transcript.jsonl',
        home / '.cache' / 'antigravity-cli' / 'brain' / 'conv-9' / '.system_generated' / 'logs' / 'transcript.jsonl',
        home / '.gemini' / 'antigravity-cli' / 'brain' / 'conv-9' / '.system_generated' / 'logs' / 'trace.jsonl',
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('not a transcript\n', encoding='utf-8')
        session = parse(_ctx(path, layout, tmp_path / 'repo', 'agy'))
        assert session.session_id == path.name
        assert session.protected is True
        assert session.activity_ns is None


def test_parse_rejects_unsupported_providers(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    path = _kimi_wire(layout, 'share', tmp_path / 'repo', 'sess-1', 60)
    with pytest.raises(ValueError, match='native_unsupported_provider'):
        parse(_ctx(path, layout, tmp_path / 'repo', 'codex'))


# --- Public manager -----------------------------------------------------------

def _stopped(fx: dict[str, object]) -> None:
    layout: PathLayout = fx['layout']
    layout.agent_runtime_path('agent1').write_text(
        json.dumps({'agent_name': 'agent1', 'state': 'stopped', 'desired_state': 'stopped', 'lifecycle_state': 'stopped',
                    'reconcile_state': 'stopped', 'pane_state': None, 'pid': None, 'runtime_pid': None}), encoding='utf-8')
    layout.ccbd_reload_drain_path.parent.mkdir(parents=True, exist_ok=True)
    layout.ccbd_reload_drain_path.write_text(json.dumps({'state': 'idle', 'items': []}), encoding='utf-8')


def _launch_binding(fx: dict[str, object], provider: str, project_root: Path, **extra: object) -> Path:
    layout: PathLayout = fx['layout']
    binding = layout.ccb_dir / f'.{provider}-agent1-session'
    binding.write_text(
        json.dumps({
            'agent_name': 'agent1', 'ccb_project_id': fx['identity'].project_id, 'ccb_session_id': 'launch-1',
            'runtime_dir': str(layout.agent_provider_runtime_dir('agent1', provider)),
            'work_dir': str(project_root), 'workspace_path': str(project_root), 'start_dir': str(project_root),
            'active': True, **extra,
        }), encoding='utf-8')
    return binding


def _kimi_fixture(tmp_path: Path, store: str = 'share') -> dict[str, object]:
    project_root = tmp_path / f'repo-kimi-{store}'
    fx = build_trusted_codex_history_fixture(project_root)
    layout: PathLayout = fx['layout']
    bound = _kimi_wire(layout, store, project_root, 'sess-bound', 110)
    old = _kimi_wire(layout, store, project_root, 'sess-old', 60)
    recent = _kimi_wire(layout, store, project_root, 'sess-recent', 2)
    state = layout.agent_provider_state_dir('agent1', 'kimi')
    binding = _launch_binding(
        fx, 'kimi', project_root,
        kimi_share_dir=str(state / 'home' / '.kimi'), kimi_code_home=str(state / 'home' / '.kimi-code'),
        kimi_session_id='sess-bound', kimi_session_path=str(bound), kimi_session_work_dir_norm=str(project_root),
    )
    return {**fx, 'provider': 'kimi', 'store': store, 'bound': bound, 'old': old, 'recent': recent, 'binding': binding}


def _grok_fixture(tmp_path: Path) -> dict[str, object]:
    project_root = tmp_path / 'repo-grok'
    fx = build_trusted_codex_history_fixture(project_root)
    layout: PathLayout = fx['layout']
    old = _grok_updates(layout, 'grok-sess-old', 60)
    recent = _grok_updates(layout, 'grok-sess-recent', 2)
    binding = _launch_binding(
        fx, 'grok', project_root, start_cmd='grok',
        grok_home=str(layout.agent_provider_state_dir('agent1', 'grok') / 'home'),
    )
    return {**fx, 'provider': 'grok', 'old': old, 'recent': recent, 'binding': binding}


def _agy_fixture(tmp_path: Path) -> dict[str, object]:
    project_root = tmp_path / 'repo-agy'
    fx = build_trusted_codex_history_fixture(project_root)
    layout: PathLayout = fx['layout']
    home = _home(layout, 'agy')
    old = _agy_transcript(home, 'conv-old', 60)
    recent = _agy_transcript(home, 'conv-recent', 2)
    stray = _write_rows(home / '.system_generated' / 'logs' / 'transcript.jsonl', [{'level': 'info'}], 90)
    binding = _launch_binding(fx, 'agy', project_root, start_cmd='agy')
    return {**fx, 'provider': 'agy', 'old': old, 'recent': recent, 'stray': stray, 'binding': binding}


_FIXTURES = {'kimi': _kimi_fixture, 'grok': _grok_fixture, 'agy': _agy_fixture}
_MALFORMED = {
    'kimi': '{"timestamp": "yesterday", "message": {"type": "TurnBegin", "payload": {"user_input": [{"text": "x"}]}}}\n',
    'grok': '{"method": "session/update", "params": {"update": {"sessionUpdate": "user_message_chunk"}}}\n',
    'agy': '{"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "yesterday", "content": "x"}\n',
}


def _preview(fx: dict[str, object], provider: str | None = None) -> tuple[HistoryManager, dict[str, object]]:
    manager = HistoryManager(fx['project_root'], clock=_MutableClock(NOW))
    return manager, manager.preview('agent1', 7, mode='age', provider=provider or str(fx['provider']))


def _rebind(fx: dict[str, object], **changes: object) -> None:
    document = json.loads(fx['binding'].read_text(encoding='utf-8'))
    fx['binding'].write_text(json.dumps({**document, **changes}), encoding='utf-8')


@pytest.mark.parametrize('store', ['share', 'code'])
def test_manager_deletes_only_the_stale_unbound_kimi_transcript(tmp_path: Path, store: str) -> None:
    fx = _kimi_fixture(tmp_path, store)
    _stopped(fx)
    manager, preview = _preview(fx)
    assert [item['provider'] for item in preview['candidates']] == ['kimi']
    assert [item['size_bytes'] for item in preview['candidates']] == [fx['old'].stat().st_size]
    assert MARKER not in json.dumps(preview)
    result = manager.cleanup(preview['preview_id'], [preview['candidates'][0]['id']])
    assert result['deleted_count'] == 1
    assert not fx['old'].exists()
    assert fx['bound'].exists() and fx['recent'].exists() and fx['binding'].exists()
    _assert_no_path_leak(result, fx['project_root'], 'sess-old', MARKER)


def test_manager_keeps_kimi_sessions_still_referenced_by_older_bindings(tmp_path: Path) -> None:
    fx = _kimi_fixture(tmp_path)
    _stopped(fx)
    project_root: Path = fx['project_root']
    previous = _kimi_wire(fx['layout'], 'share', project_root, 'sess-previous', 140)
    _rebind(fx, old_kimi_session_id='sess-previous', old_kimi_session_path=str(previous))
    manager, preview = _preview(fx)
    assert [item['size_bytes'] for item in preview['candidates']] == [fx['old'].stat().st_size]
    manager.cleanup(preview['preview_id'], [preview['candidates'][0]['id']])
    assert not fx['old'].exists()
    assert previous.exists() and fx['bound'].exists() and fx['recent'].exists()


def test_manager_keeps_a_kimi_session_shared_by_several_agents_whole(tmp_path: Path) -> None:
    fx = _kimi_fixture(tmp_path, 'code')
    _stopped(fx)
    sibling = _kimi_wire(fx['layout'], 'code', fx['project_root'], 'sess-old', 60, agent='agent-b')
    _manager, preview = _preview(fx)
    assert preview['candidates'] == []
    assert fx['old'].exists() and sibling.exists()


def test_manager_blocks_a_kimi_group_whose_bound_session_does_not_match(tmp_path: Path) -> None:
    fx = _kimi_fixture(tmp_path)
    _stopped(fx)
    _rebind(fx, kimi_session_id='sess-other')
    with pytest.raises(RuntimeError, match='native_session_unverifiable'):
        _preview(fx)
    assert fx['old'].exists()


def test_manager_deletes_only_the_stale_grok_session(tmp_path: Path) -> None:
    fx = _grok_fixture(tmp_path)
    _stopped(fx)
    manager, preview = _preview(fx)
    assert [item['provider'] for item in preview['candidates']] == ['grok']
    assert [item['size_bytes'] for item in preview['candidates']] == [fx['old'].stat().st_size]
    assert MARKER not in json.dumps(preview)
    result = manager.cleanup(preview['preview_id'], [preview['candidates'][0]['id']])
    assert result['deleted_count'] == 1
    assert not fx['old'].exists()
    assert fx['recent'].exists() and fx['binding'].exists()
    _assert_no_path_leak(result, fx['project_root'], 'grok-sess-old', MARKER)


def test_manager_never_offers_the_grok_session_named_by_the_resume_command(tmp_path: Path) -> None:
    fx = _grok_fixture(tmp_path)
    _stopped(fx)
    _rebind(fx, start_cmd='grok --session-id grok-sess-old')
    _manager, preview = _preview(fx)
    assert preview['candidates'] == []
    assert fx['old'].exists()


def test_manager_deletes_only_the_stale_agy_conversation_and_keeps_stray_logs(tmp_path: Path) -> None:
    fx = _agy_fixture(tmp_path)
    _stopped(fx)
    manager, preview = _preview(fx)
    assert [item['provider'] for item in preview['candidates']] == ['agy']
    assert [item['size_bytes'] for item in preview['candidates']] == [fx['old'].stat().st_size]
    assert MARKER not in json.dumps(preview)
    result = manager.cleanup(preview['preview_id'], [preview['candidates'][0]['id']])
    assert result['deleted_count'] == 1
    assert not fx['old'].exists()
    assert fx['recent'].exists() and fx['stray'].exists() and fx['binding'].exists()
    _assert_no_path_leak(result, fx['project_root'], 'conv-old', MARKER)


def test_manager_keeps_the_agy_conversation_named_by_the_binding(tmp_path: Path) -> None:
    fx = _agy_fixture(tmp_path)
    _stopped(fx)
    _rebind(fx, agy_conversation_id='conv-old')
    _manager, preview = _preview(fx)
    assert preview['candidates'] == []
    assert fx['old'].exists()


@pytest.mark.parametrize('provider', ['kimi', 'grok', 'agy'])
def test_manager_blocks_the_group_on_a_malformed_transcript(tmp_path: Path, provider: str) -> None:
    fx = _FIXTURES[provider](tmp_path)
    _stopped(fx)
    fx['old'].write_text(_MALFORMED[provider], encoding='utf-8')
    with pytest.raises(RuntimeError, match='native_session_unverifiable'):
        _preview(fx)
    assert fx['old'].exists()


def test_manager_blocks_kimi_transcripts_of_other_projects(tmp_path: Path) -> None:
    fx = _kimi_fixture(tmp_path)
    _stopped(fx)
    _kimi_wire(fx['layout'], 'share', tmp_path / 'someone-elses-project', 'sess-alien', 90)
    with pytest.raises(RuntimeError, match='native_session_unverifiable'):
        _preview(fx)
    assert fx['old'].exists()


def test_manager_keeps_other_providers_cleanable_when_one_group_is_unverifiable(tmp_path: Path) -> None:
    fx = _kimi_fixture(tmp_path)
    _stopped(fx)
    fx['old'].write_text(_MALFORMED['kimi'], encoding='utf-8')
    manager, preview = _preview(fx, 'all')
    assert [item['provider'] for item in preview['candidates']] == ['codex']
    assert preview['provider_summary']['kimi']['blocked_reason'] == 'native_session_unverifiable'
    manager.cleanup(preview['preview_id'], [preview['candidates'][0]['id']])
    assert not fx['old_primary'].exists()
    assert fx['old'].exists()
