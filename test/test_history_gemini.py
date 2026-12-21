from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.services.history_gemini import parse
from storage.paths import PathLayout
from test_agent_history_cleanup import NOW, HistoryManager, _MutableClock, build_trusted_codex_history_fixture

MARKER_TEXT = 'history-marker'


def _hash_dir(layout: PathLayout, agent: str, project_root: Path, slug: str) -> Path:
    project_dir = layout.agent_provider_state_dir(agent, 'gemini') / 'home' / '.gemini' / 'tmp' / slug
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / '.project_root').write_text(str(project_root.resolve()), encoding='utf-8')
    return project_dir


def _write_chat(
    project_dir: Path,
    name: str,
    *,
    session_id: str,
    age_days: float,
    marker: str = MARKER_TEXT,
    now: datetime = NOW,
    extra: dict[str, object] | None = None,
    messages: list[dict[str, object]] | None = None,
) -> Path:
    chats = project_dir / 'chats'
    chats.mkdir(parents=True, exist_ok=True)
    stamp = now - timedelta(days=age_days)
    if messages is None:
        messages = [
            {'type': 'user', 'content': marker, 'timestamp': stamp.isoformat()},
            {'type': 'gemini', 'id': 'g1', 'content': marker, 'timestamp': stamp.isoformat()},
        ]
    payload: dict[str, object] = {
        'sessionId': session_id,
        'projectHash': project_dir.name,
        'startTime': stamp.isoformat(),
        'lastUpdated': stamp.isoformat(),
        'messages': messages,
    }
    if extra:
        payload.update(extra)
    path = chats / name
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    modified = stamp.timestamp()
    os.utime(path, (modified, modified))
    return path


def _ctx(path: Path, layout: PathLayout, project_root: Path, agent: str = 'agent1', binding: dict | None = None):
    return SimpleNamespace(
        item=SimpleNamespace(path=path),
        project_root=project_root,
        state_dir=layout.agent_provider_state_dir(agent, 'gemini'),
        binding=binding or {},
        rows=lambda: iter(()),
        document=lambda: json.loads(path.read_text(encoding='utf-8')),
        marker=lambda file: file.read_text(encoding='utf-8') if file.exists() else None,
        sidecar=lambda _path: None,
    )


def _stopped_runtime(fx: dict[str, object]) -> None:
    layout: PathLayout = fx['layout']
    layout.agent_runtime_path('agent1').write_text(
        json.dumps({'agent_name': 'agent1', 'state': 'stopped', 'desired_state': 'stopped'}), encoding='utf-8'
    )
    layout.ccbd_reload_drain_path.parent.mkdir(parents=True, exist_ok=True)
    layout.ccbd_reload_drain_path.write_text(json.dumps({'state': 'idle', 'items': []}), encoding='utf-8')


def _gemini_fixture(tmp_path: Path) -> dict[str, object]:
    project_root = tmp_path / 'repo-gemini'
    fx = build_trusted_codex_history_fixture(project_root)
    layout: PathLayout = fx['layout']
    project_dir = _hash_dir(layout, 'agent1', project_root, 'repo-gemini')
    bound = _write_chat(project_dir, 'session-bound.json', session_id='sid-bound', age_days=110)
    old = _write_chat(project_dir, 'session-old.json', session_id='sid-old', age_days=60)
    recent = _write_chat(project_dir, 'session-recent.json', session_id='sid-recent', age_days=2)
    binding_path = layout.ccb_dir / '.gemini-agent1-session'
    binding_path.write_text(
        json.dumps(
            {
                'agent_name': 'agent1',
                'ccb_project_id': fx['identity'].project_id,
                'work_dir': str(project_root),
                'gemini_session_id': 'sid-bound',
                'gemini_session_path': str(bound),
                'gemini_project_hash': project_dir.name,
            }
        ),
        encoding='utf-8',
    )
    return {**fx, 'project_dir': project_dir, 'bound': bound, 'old': old, 'recent': recent, 'binding': binding_path}


def test_parse_returns_session_identity_and_activity(tmp_path: Path) -> None:
    fx = _gemini_fixture(tmp_path)
    layout: PathLayout = fx['layout']
    session = parse(_ctx(fx['old'], layout, fx['project_root']))
    assert session.session_id == 'sid-old'
    assert session.activity_ns is not None
    assert abs(session.activity_ns / 1e9 - (NOW - timedelta(days=60)).timestamp()) < 1
    assert session.protected is False
    assert session.parents == ()


def test_parse_accepts_epoch_millisecond_timestamps_and_part_lists(tmp_path: Path) -> None:
    fx = _gemini_fixture(tmp_path)
    layout: PathLayout = fx['layout']
    stamp = NOW - timedelta(days=40)
    path = _write_chat(
        fx['project_dir'],
        'session-parts.json',
        session_id='sid-parts',
        age_days=40,
        messages=[{'type': 'user', 'content': [{'text': 'hello'}], 'timestamp': int(stamp.timestamp() * 1000)}],
        extra={'lastUpdated': int(stamp.timestamp() * 1000), 'startTime': int(stamp.timestamp() * 1000)},
    )
    session = parse(_ctx(path, layout, fx['project_root']))
    assert session.session_id == 'sid-parts'
    assert session.activity_ns == int(stamp.timestamp() * 1000) * 1_000_000


@pytest.mark.parametrize(
    ('mutate', 'reason'),
    [
        (lambda d: d.update(sessionId=''), 'gemini_chat_session_id'),
        (lambda d: d.update(sessionId=42), 'gemini_chat_session_id'),
        (lambda d: d.update(messages='none'), 'gemini_chat_messages'),
        (lambda d: d.update(messages=[{'type': 'info', 'content': 'boot'}]), 'gemini_chat_no_conversation'),
        (lambda d: d.update(messages=['oops']), 'gemini_chat_message_shape'),
        (lambda d: d['messages'][0].update(timestamp='yesterday'), 'timestamp'),
    ],
)
def test_parse_rejects_invalid_metadata(tmp_path: Path, mutate, reason: str) -> None:
    fx = _gemini_fixture(tmp_path)
    layout: PathLayout = fx['layout']
    path: Path = fx['old']
    document = json.loads(path.read_text(encoding='utf-8'))
    mutate(document)
    path.write_text(json.dumps(document), encoding='utf-8')
    with pytest.raises(ValueError, match=reason):
        parse(_ctx(path, layout, fx['project_root']))


def test_parse_rejects_arbitrary_json_and_foreign_project(tmp_path: Path) -> None:
    fx = _gemini_fixture(tmp_path)
    layout: PathLayout = fx['layout']
    chats: Path = fx['project_dir'] / 'chats'
    arbitrary = chats / 'session-arb.json'
    arbitrary.write_text('[1, 2, 3]', encoding='utf-8')
    with pytest.raises(ValueError, match='gemini_chat_shape'):
        parse(_ctx(arbitrary, layout, fx['project_root']))
    foreign = chats / 'session-foreign.json'
    foreign.write_text('{"sessionId": "x", "messages": []}', encoding='utf-8')
    (fx['project_dir'] / '.project_root').write_text(str((tmp_path / 'other').resolve()), encoding='utf-8')
    with pytest.raises(ValueError, match='gemini_chat_foreign_project'):
        parse(_ctx(foreign, layout, fx['project_root']))


def test_parse_accepts_markerless_directory_named_after_project(tmp_path: Path) -> None:
    fx = _gemini_fixture(tmp_path)
    layout: PathLayout = fx['layout']
    project_dir = _hash_dir(layout, 'agent1', fx['project_root'], 'repo-gemini-1')
    (project_dir / '.project_root').unlink()
    path = _write_chat(project_dir, 'session-x.json', session_id='sid-x', age_days=50)
    assert parse(_ctx(path, layout, fx['project_root'])).session_id == 'sid-x'
    stranger = layout.agent_provider_state_dir('agent1', 'gemini') / 'home' / '.gemini' / 'tmp' / 'other-proj'
    stranger.mkdir(parents=True)
    stray = _write_chat(stranger, 'session-y.json', session_id='sid-y', age_days=50)
    with pytest.raises(ValueError, match='gemini_chat_foreign_project'):
        parse(_ctx(stray, layout, fx['project_root']))


def test_parse_protects_empty_and_non_chat_files(tmp_path: Path) -> None:
    fx = _gemini_fixture(tmp_path)
    layout: PathLayout = fx['layout']
    project_dir: Path = fx['project_dir']
    empty = _write_chat(project_dir, 'session-empty.json', session_id='sid-empty', age_days=90, messages=[])
    logs = project_dir / 'logs.json'
    logs.write_text('{}', encoding='utf-8')
    notes = project_dir / 'chats' / 'notes.txt'
    notes.write_text('{}', encoding='utf-8')
    for path in (empty, logs, notes):
        session = parse(_ctx(path, layout, fx['project_root']))
        assert session.protected is True
        assert session.activity_ns is None

def test_manager_previews_and_deletes_only_stale_gemini_chats(tmp_path: Path) -> None:
    fx = _gemini_fixture(tmp_path)
    _stopped_runtime(fx)
    manager = HistoryManager(fx['project_root'], clock=_MutableClock(NOW))
    preview = manager.preview('agent1', 30, mode='age', provider='gemini')
    assert preview['agent'] == 'agent1'
    candidates = preview['candidates']
    assert [item['provider'] for item in candidates] == ['gemini']
    assert len(candidates) == 1
    assert MARKER_TEXT not in json.dumps(preview)

    result = manager.cleanup(preview['preview_id'], [candidates[0]['id']])
    assert result['deleted_count'] == 1
    assert not fx['old'].exists()
    assert fx['bound'].exists()
    assert fx['recent'].exists()
    assert fx['binding'].exists()


def test_manager_deletion_keeps_restoration_reference_when_bound(tmp_path: Path) -> None:
    fx = _gemini_fixture(tmp_path)
    _stopped_runtime(fx)
    document = json.loads(fx['binding'].read_text(encoding='utf-8'))
    # Binding restored onto the old session: its path is now the live reference.
    document['gemini_session_id'] = 'sid-old'
    document['gemini_session_path'] = str(fx['old'])
    document['old_gemini_session_id'] = 'sid-bound'
    document['old_gemini_session_path'] = str(fx['bound'])
    fx['binding'].write_text(json.dumps(document), encoding='utf-8')
    manager = HistoryManager(fx['project_root'], clock=_MutableClock(NOW))
    preview = manager.preview('agent1', 30, mode='age', provider='gemini')
    candidates = preview['candidates']
    assert candidates == []
    assert fx['old'].exists() and fx['bound'].exists()


def test_manager_blocks_group_on_malformed_chat(tmp_path: Path) -> None:
    fx = _gemini_fixture(tmp_path)
    _stopped_runtime(fx)
    fx['old'].write_text('{"sessionId": "sid-old", "messages": "oops"}', encoding='utf-8')
    manager = HistoryManager(fx['project_root'], clock=_MutableClock(NOW))
    with pytest.raises(RuntimeError, match='native_session_unverifiable'):
        manager.preview('agent1', 30, mode='age', provider='gemini')
    assert fx['old'].exists()
