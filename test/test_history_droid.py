from __future__ import annotations

from datetime import timedelta
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.services.history_droid import parse
from cli.services.history_native import json_rows
from provider_backends.deepseek.native_log import deepseek_project_code
from storage.paths import PathLayout
from test_agent_history_cleanup import (
    NOW, HistoryManager, _assert_no_path_leak, _MutableClock, build_trusted_codex_history_fixture,
)

MARKER = 'history-marker'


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


def _ctx(path: Path, layout: PathLayout, project_root: Path, provider: str, binding: dict | None = None) -> SimpleNamespace:
    def sidecar(target: Path) -> dict | None:
        if not target.exists():
            return None
        document = json.loads(target.read_text(encoding='utf-8'))
        if not isinstance(document, dict):
            raise ValueError('expected JSON object')
        return document

    return SimpleNamespace(
        item=SimpleNamespace(path=path, provider=provider),
        project_root=project_root,
        state_dir=layout.agent_provider_state_dir('agent1', provider),
        binding=binding or {},
        rows=lambda: json_rows(path.read_bytes()),
        sidecar=sidecar,
    )


# --- Droid -------------------------------------------------------------------

def _droid_sessions(layout: PathLayout) -> Path:
    return layout.agent_provider_state_dir('agent1', 'droid') / 'home' / '.factory' / 'sessions'


def _droid_file(
    layout: PathLayout, session_id: str, cwd: Path, *, age_days: float = 60, start: dict | None = None,
    prompts: bool = True, flat: bool = False, extra: tuple[dict, ...] = (),
) -> Path:
    rows: list[dict[str, object]] = [
        {'type': 'session_start', 'version': 2, 'id': session_id, 'title': 't', 'cwd': str(cwd), **(start or {})},
    ]
    if prompts:
        rows += [
            {'type': 'message', 'id': f'{session_id}-m1', 'timestamp': _stamp(age_days),
             'message': {'role': 'user', 'content': [{'type': 'text', 'text': MARKER}]}},
            {'type': 'message', 'id': f'{session_id}-m2', 'timestamp': _stamp(age_days - 1),
             'message': {'role': 'assistant',
                         'content': [{'type': 'thinking', 'thinking': '...'}, {'type': 'text', 'text': 'r'}]}},
        ]
    sessions = _droid_sessions(layout)
    directory = sessions if flat else sessions / str(cwd).replace('/', '-')
    return _write_rows(directory / f'{session_id}.jsonl', [*rows, *extra], age_days)


def test_droid_parse_returns_identity_with_activity_apart_from_conversation_time(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    compaction = {'type': 'compaction_state', 'id': 'c1', 'timestamp': _stamp(58), 'summaryText': 's'}
    path = _droid_file(layout, 'sid-1', tmp_path / 'repo', extra=(compaction,))
    session = parse(_ctx(path, layout, tmp_path / 'repo', 'droid'))
    assert session.session_id == 'sid-1'
    assert session.protected is False
    assert session.parents == ()
    assert _near(session.message_ns, 59)
    assert _near(session.activity_ns, 58)


def test_droid_parse_accepts_legacy_flat_layout_and_missing_declared_id(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    path = _droid_file(layout, 'sid-flat', tmp_path / 'repo', flat=True, start={'id': '', 'parent': '', 'callingSessionId': None})
    session = parse(_ctx(path, layout, tmp_path / 'repo', 'droid'))
    assert session.session_id == 'sid-flat'
    assert session.parents == ()
    assert session.protected is False


@pytest.mark.parametrize(
    ('mutate', 'reason'),
    [
        (lambda rows: rows.pop(0), 'droid_session_start_missing'),
        (lambda rows: rows[0].update(id='other'), 'droid_session_identity'),
        (lambda rows: rows[0].update(cwd=''), 'droid_cwd_invalid'),
        (lambda rows: rows[0].update(cwd='relative/repo'), 'droid_cwd_invalid'),
        (lambda rows: rows[0].update(cwd='/elsewhere/repo'), 'droid_foreign_project'),
        (lambda rows: rows[0].update(parent=7), 'droid_lineage'),
        (lambda rows: rows.insert(1, {'type': 'session_start', 'id': 'sid-1'}), 'droid_session_start_duplicate'),
        (lambda rows: rows[1].pop('type'), 'droid_record_type'),
        (lambda rows: rows[1].pop('message'), 'droid_message_shape'),
        (lambda rows: rows[1]['message'].update(content={'text': 'x'}), 'droid_message_shape'),
        (lambda rows: rows[1].update(timestamp='yesterday'), 'timestamp'),
    ],
)
def test_droid_parse_rejects_unverifiable_transcripts(tmp_path: Path, mutate, reason: str) -> None:
    layout = PathLayout(tmp_path / 'repo')
    path = _droid_file(layout, 'sid-1', tmp_path / 'repo')
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
    mutate(rows)
    _write_rows(path, rows, 60)
    with pytest.raises(ValueError, match=reason):
        parse(_ctx(path, layout, tmp_path / 'repo', 'droid'))


def test_droid_parse_rejects_unexpected_path_shapes(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    rows = [json.loads(line) for line in _droid_file(layout, 'sid-1', tmp_path / 'repo').read_text(encoding='utf-8').splitlines()]
    deep = _write_rows(_droid_sessions(layout) / 'a' / 'b' / 'sid-1.jsonl', rows, 60)
    outside = _write_rows(layout.agent_provider_state_dir('agent1', 'droid') / 'sid-1.jsonl', rows, 60)
    for path in (deep, outside):
        with pytest.raises(ValueError, match='droid_transcript_path_shape'):
            parse(_ctx(path, layout, tmp_path / 'repo', 'droid'))


def test_droid_parse_keeps_forks_and_subagents_with_their_origins(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    fork = _droid_file(layout, 'sid-fork', tmp_path / 'repo', start={'parent': 'sid-bound', 'forkedAtMessageId': 'm9'})
    sub = _droid_file(layout, 'sid-sub', tmp_path / 'repo', start={'callingSessionId': 'sid-bound', 'callingToolUseId': 'tu-1'})
    for path in (fork, sub):
        session = parse(_ctx(path, layout, tmp_path / 'repo', 'droid'))
        assert session.parents == ('sid-bound',)
        assert session.protected is True
        assert _near(session.activity_ns, 59)


def test_droid_parse_protects_sessions_without_a_user_prompt(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    tool_result = {'type': 'message', 'id': 'm3', 'timestamp': _stamp(50),
                   'message': {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 't1', 'content': 'r'}]}}
    for path in (_droid_file(layout, 'sid-empty', tmp_path / 'repo', prompts=False),
                 _droid_file(layout, 'sid-tool', tmp_path / 'repo', prompts=False, extra=(tool_result,))):
        session = parse(_ctx(path, layout, tmp_path / 'repo', 'droid'))
        assert session.protected is True
        assert session.activity_ns is None
        assert session.message_ns is None


def test_droid_parse_binds_the_transcript_at_the_recorded_path_only(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    bound = _droid_file(layout, 'sid-1', tmp_path / 'repo')
    binding = {'droid_session_path': str(bound), 'droid_session_id': 'sid-other'}
    with pytest.raises(ValueError, match='droid_bound_session_mismatch'):
        parse(_ctx(bound, layout, tmp_path / 'repo', 'droid', binding))
    other = _droid_file(layout, 'sid-2', tmp_path / 'repo', age_days=30)
    assert parse(_ctx(other, layout, tmp_path / 'repo', 'droid', binding)).session_id == 'sid-2'


def test_droid_parse_accepts_the_bound_workspace_as_project_directory(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    workspace = tmp_path / 'workspace-agent1'
    path = _droid_file(layout, 'sid-w', workspace / 'pkg')
    with pytest.raises(ValueError, match='droid_foreign_project'):
        parse(_ctx(path, layout, tmp_path / 'repo', 'droid'))
    with pytest.raises(ValueError, match='unverified working directory'):
        parse(_ctx(path, layout, tmp_path / 'repo', 'droid', {'work_dir': str(workspace)}))
    binding = {'project_root': str(tmp_path / 'repo'), 'workspace_path': str(workspace), 'work_dir': str(workspace)}
    assert parse(_ctx(path, layout, tmp_path / 'repo', 'droid', binding)).session_id == 'sid-w'


# --- DeepSeek ----------------------------------------------------------------

def _deepseek_project_dir(layout: PathLayout, work_dir: Path) -> Path:
    return (layout.agent_provider_state_dir('agent1', 'deepseek') / 'home' / '.deepcode' / 'projects'
            / deepseek_project_code(work_dir))


def _deepseek_rows(session_id: str, age_days: float) -> list[dict[str, object]]:
    base = {'sessionId': session_id, 'contentParams': None, 'messageParams': None, 'compacted': False,
            'createTime': _stamp(age_days), 'updateTime': _stamp(age_days)}
    return [
        {**base, 'id': f'{session_id}-m1', 'role': 'system', 'content': 'You are Deep Code.', 'visible': False},
        {**base, 'id': f'{session_id}-m2', 'role': 'user', 'content': MARKER, 'visible': True,
         'meta': {'userPrompt': {'text': MARKER}}, 'checkpointHash': 'c1'},
        {**base, 'id': f'{session_id}-m3', 'role': 'assistant', 'content': 'r', 'visible': True},
    ]


def _deepseek_file(layout: PathLayout, work_dir: Path, session_id: str, *, age_days: float = 60,
                   rows: list[dict[str, object]] | None = None) -> Path:
    return _write_rows(_deepseek_project_dir(layout, work_dir) / f'{session_id}.jsonl',
                       _deepseek_rows(session_id, age_days) if rows is None else rows, age_days)


def _entry(session_id: str, age_days: float, **extra) -> dict[str, object]:
    return {'id': session_id, 'summary': 'q', 'assistantReply': 'r', 'status': 'completed', 'failReason': None,
            'usage': None, 'activeTokens': 0, 'createTime': _stamp(age_days), 'updateTime': _stamp(age_days),
            'processes': None, **extra}


def _write_index(project_dir: Path, entries: list[dict[str, object]], original: Path) -> Path:
    project_dir.mkdir(parents=True, exist_ok=True)
    path = project_dir / 'sessions-index.json'
    path.write_text(json.dumps({'version': 1, 'entries': entries, 'originalPath': str(original)}, indent=2) + '\n',
                    encoding='utf-8')
    return path


@pytest.mark.parametrize('name', ['repo', 'repo-' + 'x' * 80], ids=['legacy-code', 'hashed-code'])
def test_deepseek_parse_returns_orphan_identity_without_requiring_a_native_binding(tmp_path: Path, name: str) -> None:
    layout = PathLayout(tmp_path / 'repo')
    work_dir = tmp_path / name
    path = _deepseek_file(layout, work_dir, 'sid-1')
    state = layout.agent_provider_state_dir('agent1', 'deepseek')
    launch = {'ccb_session_id': 'launch-1', 'work_dir': str(work_dir), 'deepseek_home': str(state / 'home')}
    launch.update(project_root=str(tmp_path / 'repo'), workspace_path=str(work_dir))
    session = parse(_ctx(path, layout, tmp_path / 'repo', 'deepseek', launch))
    assert (session.session_id, session.protected, session.parents) == ('sid-1', False, ())
    assert _near(session.message_ns, 60)
    assert _near(session.activity_ns, 60)


def test_deepseek_parse_keeps_indexed_logs_and_fork_lineage(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    listed = _deepseek_file(layout, tmp_path / 'repo', 'sid-listed')
    fork = _deepseek_file(layout, tmp_path / 'repo', 'sid-fork', age_days=30)
    # A rename touches only the index entry: activity moves, conversation time does not.
    _write_index(listed.parent,
                 [_entry('sid-listed', 55),
                  _entry('sid-fork', 30, forkedFrom={'sessionId': 'sid-listed', 'messageId': 'sid-listed-m3'})],
                 tmp_path / 'repo')
    session = parse(_ctx(listed, layout, tmp_path / 'repo', 'deepseek'))
    assert session.protected is True
    assert session.parents == ()
    assert _near(session.message_ns, 60)
    assert _near(session.activity_ns, 55)
    forked = parse(_ctx(fork, layout, tmp_path / 'repo', 'deepseek'))
    assert forked.protected is True
    assert forked.parents == ('sid-listed',)


def test_deepseek_parse_requires_the_project_directory_and_index_to_match_the_project(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    with pytest.raises(ValueError, match='deepseek_project_mismatch'):
        parse(_ctx(_deepseek_file(layout, tmp_path / 'other', 'sid-1'), layout, tmp_path / 'repo', 'deepseek'))
    workspace = tmp_path / 'workspace-agent1'
    linked = _deepseek_file(layout, workspace, 'sid-1')
    launch = {'work_dir': str(workspace), 'project_root': str(tmp_path / 'repo'), 'workspace_path': str(workspace)}
    assert parse(_ctx(linked, layout, tmp_path / 'repo', 'deepseek', launch)).session_id == 'sid-1'
    _write_index(linked.parent, [_entry('sid-1', 60)], tmp_path / 'elsewhere')
    with pytest.raises(ValueError, match='deepseek_project_mismatch'):
        parse(_ctx(linked, layout, tmp_path / 'repo', 'deepseek', launch))


@pytest.mark.parametrize(
    ('mutate', 'reason'),
    [
        (lambda rows: rows[1].pop('role'), 'deepseek_message_role'),
        (lambda rows: rows[1].update(role='bot'), 'deepseek_message_role'),
        (lambda rows: rows[1].update(sessionId='sid-other'), 'deepseek_session_mismatch'),
        (lambda rows: rows[1].update(content=42), 'deepseek_message_shape'),
        (lambda rows: rows[1].update(updateTime='soon'), 'timestamp'),
        (lambda rows: rows.__setitem__(slice(None), [{'type': 'user', 'text': MARKER}]), 'deepseek_message_role'),
    ],
)
def test_deepseek_parse_rejects_unverifiable_logs(tmp_path: Path, mutate, reason: str) -> None:
    layout = PathLayout(tmp_path / 'repo')
    rows = _deepseek_rows('sid-1', 60)
    mutate(rows)
    path = _deepseek_file(layout, tmp_path / 'repo', 'sid-1', rows=rows)
    with pytest.raises(ValueError, match=reason):
        parse(_ctx(path, layout, tmp_path / 'repo', 'deepseek'))


def test_deepseek_parse_fails_closed_on_an_unverifiable_index(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    path = _deepseek_file(layout, tmp_path / 'repo', 'sid-1')
    index = path.parent / 'sessions-index.json'
    for text, reason in (('[]', 'expected JSON object'), ('{"version": 1, "entries": "none"}', 'deepseek_index_shape'),
                         ('{not json', 'Expecting')):
        index.write_text(text, encoding='utf-8')
        with pytest.raises(ValueError, match=reason):
            parse(_ctx(path, layout, tmp_path / 'repo', 'deepseek'))
    _write_index(path.parent, [_entry('sid-1', 60, forkedFrom='sid-2')], tmp_path / 'repo')
    with pytest.raises(ValueError, match='deepseek_fork_lineage'):
        parse(_ctx(path, layout, tmp_path / 'repo', 'deepseek'))


def test_deepseek_parse_protects_non_conversations_and_unexpected_paths(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo')
    system_only = _deepseek_file(layout, tmp_path / 'repo', 'sid-1', rows=_deepseek_rows('sid-1', 60)[:1])
    session = parse(_ctx(system_only, layout, tmp_path / 'repo', 'deepseek'))
    assert session.protected is True
    assert session.activity_ns is None
    nested = _write_rows(_deepseek_project_dir(layout, tmp_path / 'repo') / 'images' / 'sid-1' / 'pasted.jsonl',
                         _deepseek_rows('sid-1', 60), 60)
    with pytest.raises(ValueError, match='deepseek_transcript_path_shape'):
        parse(_ctx(nested, layout, tmp_path / 'repo', 'deepseek'))


# --- Public manager ----------------------------------------------------------

def _stopped(fx: dict[str, object]) -> None:
    layout: PathLayout = fx['layout']
    layout.agent_runtime_path('agent1').write_text(
        json.dumps({'agent_name': 'agent1', 'state': 'stopped', 'desired_state': 'stopped', 'lifecycle_state': 'stopped',
                    'reconcile_state': 'stopped', 'pane_state': None, 'pid': None, 'runtime_pid': None}), encoding='utf-8')
    layout.ccbd_reload_drain_path.parent.mkdir(parents=True, exist_ok=True)
    layout.ccbd_reload_drain_path.write_text(json.dumps({'state': 'idle', 'items': []}), encoding='utf-8')


def _droid_fixture(tmp_path: Path) -> dict[str, object]:
    project_root = tmp_path / 'repo-droid'
    fx = build_trusted_codex_history_fixture(project_root)
    layout: PathLayout = fx['layout']
    bound = _droid_file(layout, 'sid-bound', project_root, age_days=110)
    old = _droid_file(layout, 'sid-old', project_root, age_days=60)
    recent = _droid_file(layout, 'sid-recent', project_root, age_days=2)
    binding = layout.ccb_dir / '.droid-agent1-session'
    binding.write_text(
        json.dumps({
            'agent_name': 'agent1', 'ccb_project_id': fx['identity'].project_id, 'ccb_session_id': 'launch-1',
            'runtime_dir': str(layout.agent_provider_runtime_dir('agent1', 'droid')),
            'work_dir': str(project_root), 'workspace_path': str(project_root), 'start_dir': str(project_root),
            'droid_home': str(layout.agent_provider_state_dir('agent1', 'droid') / 'home'),
            'droid_sessions_root': str(_droid_sessions(layout)),
            'droid_session_id': 'sid-bound', 'droid_session_path': str(bound), 'active': True,
        }), encoding='utf-8')
    return {**fx, 'provider': 'droid', 'bound': bound, 'old': old, 'recent': recent, 'binding': binding}


def _deepseek_fixture(tmp_path: Path) -> dict[str, object]:
    project_root = tmp_path / 'repo-deepseek'
    fx = build_trusted_codex_history_fixture(project_root)
    layout: PathLayout = fx['layout']
    old = _deepseek_file(layout, project_root, 'sid-old', age_days=100)
    listed = _deepseek_file(layout, project_root, 'sid-listed', age_days=60)
    recent = _deepseek_file(layout, project_root, 'sid-recent', age_days=2)
    index = _write_index(old.parent, [_entry('sid-listed', 55), _entry('sid-recent', 2)], project_root)
    binding = layout.ccb_dir / '.deepseek-agent1-session'
    binding.write_text(
        json.dumps({
            'agent_name': 'agent1', 'ccb_project_id': fx['identity'].project_id, 'ccb_session_id': 'launch-1',
            'runtime_dir': str(layout.agent_provider_runtime_dir('agent1', 'deepseek')),
            'work_dir': str(project_root), 'workspace_path': str(project_root), 'start_dir': str(project_root),
            'start_cmd': 'deepcode', 'deepseek_home': str(layout.agent_provider_state_dir('agent1', 'deepseek') / 'home'),
        }), encoding='utf-8')
    return {**fx, 'provider': 'deepseek', 'old': old, 'listed': listed, 'recent': recent, 'index': index, 'binding': binding}


def _preview(fx: dict[str, object], provider: str) -> tuple[HistoryManager, dict[str, object]]:
    manager = HistoryManager(fx['project_root'], clock=_MutableClock(NOW))
    return manager, manager.preview('agent1', 7, mode='age', provider=provider)


def _candidate_sizes(preview: dict[str, object]) -> list[int]:
    return [item['size_bytes'] for item in preview['candidates']]


def test_manager_deletes_only_the_stale_unbound_droid_transcript(tmp_path: Path) -> None:
    fx = _droid_fixture(tmp_path)
    _stopped(fx)
    manager, preview = _preview(fx, 'droid')
    assert [item['provider'] for item in preview['candidates']] == ['droid']
    assert _candidate_sizes(preview) == [fx['old'].stat().st_size]
    assert MARKER not in json.dumps(preview)
    result = manager.cleanup(preview['preview_id'], [preview['candidates'][0]['id']])
    assert result['deleted_count'] == 1
    assert not fx['old'].exists()
    assert fx['bound'].exists() and fx['recent'].exists() and fx['binding'].exists()
    _assert_no_path_leak(result, fx['project_root'], 'sid-old', MARKER)


def test_manager_keeps_droid_forks_subagents_and_old_bindings(tmp_path: Path) -> None:
    fx = _droid_fixture(tmp_path)
    _stopped(fx)
    project_root: Path = fx['project_root']
    layout: PathLayout = fx['layout']
    fork = _droid_file(layout, 'sid-fork', project_root, age_days=90,
                       start={'parent': 'sid-bound', 'forkedAtMessageId': 'sid-bound-m2'})
    sub = _droid_file(layout, 'sid-sub', project_root, age_days=80, start={'callingSessionId': 'sid-bound'})
    previous = _droid_file(layout, 'sid-previous', project_root, age_days=140)
    document = json.loads(fx['binding'].read_text(encoding='utf-8'))
    document.update(old_droid_session_id='sid-previous', old_droid_session_path=str(previous))
    fx['binding'].write_text(json.dumps(document), encoding='utf-8')
    manager, preview = _preview(fx, 'droid')
    assert _candidate_sizes(preview) == [fx['old'].stat().st_size]
    manager.cleanup(preview['preview_id'], [preview['candidates'][0]['id']])
    for kept in (fx['bound'], fork, sub, previous, fx['recent']):
        assert kept.exists()


def test_manager_does_not_depend_on_the_droid_settings_sidecar(tmp_path: Path) -> None:
    fx = _droid_fixture(tmp_path)
    _stopped(fx)
    (fx['old'].parent / 'sid-old.settings.json').write_text('{"model": "clau', encoding='utf-8')
    manager, preview = _preview(fx, 'droid')
    assert _candidate_sizes(preview) == [fx['old'].stat().st_size]
    manager.cleanup(preview['preview_id'], [preview['candidates'][0]['id']])
    assert not fx['old'].exists()


def test_manager_deletes_only_deepseek_logs_dropped_from_the_native_index(tmp_path: Path) -> None:
    fx = _deepseek_fixture(tmp_path)
    _stopped(fx)
    manager, preview = _preview(fx, 'deepseek')
    assert [item['provider'] for item in preview['candidates']] == ['deepseek']
    assert _candidate_sizes(preview) == [fx['old'].stat().st_size]
    assert preview['candidates'][0]['latest'] is False
    assert MARKER not in json.dumps(preview)
    result = manager.cleanup(preview['preview_id'], [preview['candidates'][0]['id']])
    assert result['deleted_count'] == 1
    assert not fx['old'].exists()
    assert fx['listed'].exists() and fx['recent'].exists() and fx['index'].exists() and fx['binding'].exists()
    _assert_no_path_leak(result, fx['project_root'], 'sid-old', MARKER)


def test_manager_never_offers_deepseek_logs_still_listed_in_the_index(tmp_path: Path) -> None:
    fx = _deepseek_fixture(tmp_path)
    _stopped(fx)
    _write_index(fx['old'].parent, [_entry('sid-old', 99), _entry('sid-listed', 55), _entry('sid-recent', 2)], fx['project_root'])
    _manager, preview = _preview(fx, 'deepseek')
    assert preview['candidates'] == []
    assert preview['retained_count'] == 3


@pytest.mark.parametrize('provider', ['droid', 'deepseek'])
def test_manager_blocks_the_group_on_a_malformed_transcript(tmp_path: Path, provider: str) -> None:
    fx = (_droid_fixture if provider == 'droid' else _deepseek_fixture)(tmp_path)
    _stopped(fx)
    fx['old'].write_text('{"type": "message", "id": "m", "message": {"role": "user", "content": "x"}}\n', encoding='utf-8')
    with pytest.raises(RuntimeError, match='native_session_unverifiable'):
        _preview(fx, provider)
    assert fx['old'].exists()


@pytest.mark.parametrize('provider', ['droid', 'deepseek'])
def test_manager_blocks_transcripts_of_other_projects(tmp_path: Path, provider: str) -> None:
    fx = (_droid_fixture if provider == 'droid' else _deepseek_fixture)(tmp_path)
    _stopped(fx)
    layout: PathLayout = fx['layout']
    elsewhere = tmp_path / 'someone-elses-project'
    if provider == 'droid':
        _droid_file(layout, 'sid-alien', elsewhere, age_days=90)
    else:
        _deepseek_file(layout, elsewhere, 'sid-alien', age_days=90)
    with pytest.raises(RuntimeError, match='native_session_unverifiable'):
        _preview(fx, provider)
    assert fx['old'].exists()


def test_manager_keeps_other_providers_cleanable_when_one_group_is_unverifiable(tmp_path: Path) -> None:
    fx = _droid_fixture(tmp_path)
    _stopped(fx)
    fx['old'].write_text('not json\n', encoding='utf-8')
    manager, preview = _preview(fx, 'all')
    assert [item['provider'] for item in preview['candidates']] == ['codex']
    assert preview['provider_summary']['droid']['blocked_reason'] == 'native_session_unverifiable'
    manager.cleanup(preview['preview_id'], [preview['candidates'][0]['id']])
    assert not fx['old_primary'].exists()
    assert fx['old'].exists()


def test_manager_rejects_cleanup_after_the_deepseek_index_changes(tmp_path: Path) -> None:
    fx = _deepseek_fixture(tmp_path)
    _stopped(fx)
    manager, preview = _preview(fx, 'deepseek')
    assert len(preview['candidates']) == 1
    fx['index'].write_text(fx['index'].read_text(encoding='utf-8') + '\n', encoding='utf-8')
    with pytest.raises(RuntimeError, match='preview_preflight_changed'):
        manager.cleanup(preview['preview_id'], [preview['candidates'][0]['id']])
    assert fx['old'].exists()
