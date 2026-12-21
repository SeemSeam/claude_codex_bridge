from __future__ import annotations

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.services.history_claude import parse
from provider_backends.claude.resolver_runtime.pathing import project_key_for_path
from storage.paths import PathLayout
from test_agent_history_cleanup import NOW, HistoryManager, _MutableClock, build_trusted_codex_history_fixture

SECRET = 'sensitive-history-body'


def _sid(mark: int) -> str:
    return f'{mark:08d}-0000-4000-8000-000000000000'


BOUND_ID, OLD_ID, RECENT_ID = _sid(1), _sid(2), _sid(3)


def _stamp(age_days: float, now: datetime = NOW) -> str:
    return (now - timedelta(days=age_days)).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _ns(age_days: float) -> int:
    return int((NOW - timedelta(days=age_days)).timestamp() * 1000) * 1_000_000


def _row(entry_type: str, session_id: str, cwd: Path, stamp: str, content: object, **extra: object) -> dict[str, object]:
    row: dict[str, object] = {
        'parentUuid': None,
        'isSidechain': False,
        'userType': 'external',
        'cwd': str(cwd),
        'sessionId': session_id,
        'version': '2.0.14',
        'gitBranch': 'main',
        'type': entry_type,
        'message': {'role': entry_type, 'content': content},
        'uuid': f'{session_id}-{entry_type}',
        'timestamp': stamp,
    }
    row.update(extra)
    return row


def _exchange(session_id: str, cwd: Path, age_days: float, **extra: object) -> list[dict[str, object]]:
    stamp = _stamp(age_days)
    return [
        _row('user', session_id, cwd, stamp, SECRET, **extra),
        _row('assistant', session_id, cwd, stamp, [{'type': 'text', 'text': SECRET}], **extra),
    ]


def _without(rows: list[dict[str, object]], key: str) -> list[dict[str, object]]:
    for row in rows:
        row.pop(key, None)
    return rows


def _write(path: Path, rows: list[object], *, age_days: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(row if isinstance(row, str) else json.dumps(row) + '\n' for row in rows), encoding='utf-8')
    modified = (NOW - timedelta(days=age_days)).timestamp()
    os.utime(path, (modified, modified))
    return path


def _write_index(project_dir: Path, *sessions: Path) -> Path:
    path = project_dir / 'sessions-index.json'
    path.write_text(
        json.dumps(
            {
                'entries': [
                    {
                        'sessionId': session.stem,
                        'projectPath': str(session.parents[1]),
                        'fullPath': str(session),
                        'fileMtime': int(session.stat().st_mtime * 1000),
                        'messageCount': 2,
                        'isSidechain': False,
                    }
                    for session in sessions
                ]
            }
        ),
        encoding='utf-8',
    )
    return path


class _Context:
    """Strict stand-in for ``NativeContext``: real rows, real index, no caching."""

    def __init__(self, path: Path, *, project_root: Path, state_dir: Path) -> None:
        self.item = SimpleNamespace(path=path, version=SimpleNamespace(mtime_ns=path.stat().st_mtime_ns))
        self.project_root = project_root
        self.state_dir = state_dir
        self.binding: dict[str, object] = {}

    def rows(self):
        for line in self.item.path.read_text(encoding='utf-8').splitlines():
            if line.strip():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError('expected JSON object')
                yield row

    def sidecar(self, path: Path):
        return json.loads(path.read_text(encoding='utf-8')) if path.exists() else None


def _claude_fixture(tmp_path: Path) -> dict[str, object]:
    project_root = tmp_path / 'repo-claude'
    fx = build_trusted_codex_history_fixture(project_root)
    layout: PathLayout = fx['layout']
    state_dir = layout.agent_provider_state_dir('agent1', 'claude')
    project_dir = state_dir / 'home' / '.claude' / 'projects' / project_key_for_path(project_root)
    bound = _write(project_dir / f'{BOUND_ID}.jsonl', _exchange(BOUND_ID, project_root, 110), age_days=110)
    old = _write(project_dir / f'{OLD_ID}.jsonl', _exchange(OLD_ID, project_root, 60), age_days=60)
    recent = _write(project_dir / f'{RECENT_ID}.jsonl', _exchange(RECENT_ID, project_root, 2), age_days=2)
    binding = layout.ccb_dir / '.claude-agent1-session'
    binding.write_text(
        json.dumps(
            {
                'agent_name': 'agent1',
                'ccb_project_id': fx['identity'].project_id,
                'work_dir': str(project_root),
                'claude_session_id': BOUND_ID,
                'claude_session_path': str(bound),
            }
        ),
        encoding='utf-8',
    )
    return {
        **fx,
        'claude_state_dir': state_dir,
        'claude_project_dir': project_dir,
        'claude_bound': bound,
        'claude_old': old,
        'claude_recent': recent,
        'claude_binding': binding,
    }


def _ctx(fx: dict[str, object], path: Path) -> _Context:
    return _Context(path, project_root=fx['project_root'], state_dir=fx['claude_state_dir'])


def _stopped_runtime(fx: dict[str, object]) -> None:
    layout: PathLayout = fx['layout']
    layout.agent_runtime_path('agent1').write_text(
        json.dumps({'agent_name': 'agent1', 'state': 'stopped', 'desired_state': 'stopped'}), encoding='utf-8'
    )
    layout.ccbd_reload_drain_path.parent.mkdir(parents=True, exist_ok=True)
    layout.ccbd_reload_drain_path.write_text(json.dumps({'state': 'idle', 'items': []}), encoding='utf-8')


def test_parse_returns_session_identity_and_activity(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    session = parse(_ctx(fx, fx['claude_old']))
    assert session.session_id == OLD_ID
    assert session.activity_ns == _ns(60)
    assert session.parents == ()
    assert session.protected is False


def test_parse_reports_latest_message_and_falls_back_to_mtime(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    project_dir: Path = fx['claude_project_dir']
    project_root: Path = fx['project_root']
    rows = [
        {'type': 'summary', 'summary': 'prior context', 'leafUuid': 'u-assistant'},
        _row('user', OLD_ID, project_root, _stamp(60), SECRET),
        _row('assistant', OLD_ID, project_root, _stamp(50), [
            {'type': 'tool_use', 'id': 'toolu_1', 'name': 'Bash', 'input': {'command': 'ls'}},
        ]),
    ]
    latest = _write(project_dir / f'{OLD_ID}.jsonl', rows, age_days=5)
    assert parse(_ctx(fx, latest)).activity_ns == _ns(50)
    undated = _write(
        project_dir / f'{RECENT_ID}.jsonl', _without(_exchange(RECENT_ID, project_root, 40), 'timestamp'), age_days=40
    )
    assert parse(_ctx(fx, undated)).activity_ns == undated.stat().st_mtime_ns


def test_parse_links_nested_sidechain_to_parent_without_parsing_it(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    project_dir: Path = fx['claude_project_dir']
    sidechain = _write(project_dir / OLD_ID / 'subagents' / 'agent-a1.jsonl', ['{"parentUuid":null,"isSidechain":tr'], age_days=59)
    session = parse(_ctx(fx, sidechain))
    assert session.session_id == 'agent-a1'
    assert session.parents == (str(project_dir / f'{OLD_ID}.jsonl'),)
    assert session.protected is True
    assert session.activity_ns is None


def test_parse_links_legacy_and_beside_parent_sidechains_by_session_id(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    project_dir: Path = fx['claude_project_dir']
    project_root: Path = fx['project_root']
    legacy = _write(
        project_dir / 'subagents' / 'agent-b2.jsonl',
        _exchange(OLD_ID, project_root, 59, isSidechain=True),
        age_days=59,
    )
    assert parse(_ctx(fx, legacy)).parents == (OLD_ID,)
    beside = _write(
        project_dir / f'{_sid(4)}.jsonl', _exchange(OLD_ID, project_root, 59, isSidechain=True), age_days=59
    )
    session = parse(_ctx(fx, beside))
    assert session.parents == (OLD_ID,)
    assert session.protected is True


def test_parse_protects_unknown_shapes_and_non_conversation_transcripts(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    project_dir: Path = fx['claude_project_dir']
    project_root: Path = fx['project_root']
    state_dir: Path = fx['claude_state_dir']
    exchange = _exchange(OLD_ID, project_root, 59)
    housekeeping = [
        {'type': 'file-history-snapshot', 'messageId': 'u-user', 'snapshot': {'trackedFileBackups': {}, 'timestamp': _stamp(1)}},
        {'type': 'ai-title', 'title': 'demo'},
        {'type': 'agent-name', 'agentName': 'claude'},
        {'type': 'mode', 'mode': 'default'},
        {'type': 'permission-mode', 'mode': 'default'},
        {'type': 'summary', 'summary': 'prior context', 'leafUuid': 'u-user'},
        {'type': 'system', 'subtype': 'compact_boundary', 'cwd': str(project_root), 'sessionId': OLD_ID, 'timestamp': _stamp(1)},
        {'type': 'queue-operation', 'operation': 'enqueue', 'content': SECRET, 'sessionId': OLD_ID, 'timestamp': _stamp(1)},
        {'type': 'attachment', 'attachment': {'type': 'todo', 'todos': []}, 'timestamp': _stamp(1)},
        _row('user', OLD_ID, project_root, _stamp(1), ''),
        _row('assistant', OLD_ID, project_root, _stamp(1), []),
    ]
    paths = [
        _write(path, rows, age_days=90)
        for path, rows in (
            (project_dir / f'{OLD_ID}.jsonl', housekeeping),
            (project_dir / 'notes copy.jsonl', housekeeping),
            (project_dir / OLD_ID / 'tool-results' / 'toolu_1.jsonl', exchange),
            (project_dir / 'deep' / f'{OLD_ID}.jsonl', exchange),
            (project_dir / f'{OLD_ID}.JSONL', exchange),
            (state_dir / 'home' / '.claude' / f'{OLD_ID}.jsonl', exchange),
            (project_dir / f'{_sid(9)}.jsonl', []),
        )
    ]
    for path in paths:
        session = parse(_ctx(fx, path))
        assert (session.protected, session.activity_ns, session.parents) == (True, None, ())


def test_parse_rejects_names_that_are_not_session_ids(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    project_dir: Path = fx['claude_project_dir']
    renamed = _write(project_dir / 'notes copy.jsonl', _exchange(OLD_ID, fx['project_root'], 59), age_days=59)
    with pytest.raises(ValueError, match='claude_session_id'):
        parse(_ctx(fx, renamed))


@pytest.mark.parametrize(
    ('mutate', 'reason'),
    [
        (lambda rows: rows[0].update(timestamp='yesterday'), 'timestamp'),
        (lambda rows: rows[0].update(cwd=42), 'claude_project_path'),
        (lambda rows: rows[0].update(cwd=' '), 'claude_project_path'),
        (lambda rows: rows[0].update(isSidechain=True, sessionId=['x']), 'claude_session_id'),
        (lambda rows: rows[0].update(sessionId=RECENT_ID), 'claude_session_id'),
        (lambda rows: rows[0].pop('sessionId'), 'claude_session_id'),
        (lambda rows: rows.append('{not json'), '.'),
        (lambda rows: rows.append('[1, 2, 3]'), '.'),
    ],
)
def test_parse_rejects_malformed_transcripts(tmp_path: Path, mutate, reason: str) -> None:
    fx = _claude_fixture(tmp_path)
    project_dir: Path = fx['claude_project_dir']
    rows = _exchange(OLD_ID, fx['project_root'], 59)
    mutate(rows)
    path = _write(project_dir / f'{OLD_ID}.jsonl', rows, age_days=59)
    with pytest.raises(ValueError, match=reason):
        parse(_ctx(fx, path))


def test_parse_requires_project_membership(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    project_dir: Path = fx['claude_project_dir']
    project_root: Path = fx['project_root']
    other_dir = project_dir.parent / project_key_for_path(tmp_path / 'other')
    foreign = _write(project_dir / f'{_sid(4)}.jsonl', _exchange(_sid(4), tmp_path / 'other', 59), age_days=59)
    with pytest.raises(ValueError, match='claude_foreign_project'):
        parse(_ctx(fx, foreign))
    # Agent work dirs below the project root belong to the project wherever Claude filed them.
    workspace = _write(other_dir / f'{_sid(5)}.jsonl', _exchange(_sid(5), project_root / '.ccb' / 'workspaces' / 'agent1', 59), age_days=59)
    mixed = _write(
        project_dir / f'{_sid(6)}.jsonl',
        [_row('user', _sid(6), tmp_path / 'other', _stamp(59), SECRET), _row('assistant', _sid(6), project_root, _stamp(58), SECRET)],
        age_days=59,
    )
    assert parse(_ctx(fx, workspace)).protected is False
    with pytest.raises(ValueError, match='claude_foreign_project'):
        parse(_ctx(fx, mixed))
    undated = _write(project_dir / f'{_sid(7)}.jsonl', _without(_exchange(_sid(7), project_root, 59), 'cwd'), age_days=59)
    assert parse(_ctx(fx, undated)).protected is False
    misplaced = _write(other_dir / f'{_sid(8)}.jsonl', _without(_exchange(_sid(8), project_root, 59), 'cwd'), age_days=59)
    with pytest.raises(ValueError, match='claude_project_unverified'):
        parse(_ctx(fx, misplaced))


def test_parse_protects_transcripts_still_listed_in_the_session_index(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    project_dir: Path = fx['claude_project_dir']
    old: Path = fx['claude_old']
    index = project_dir / 'sessions-index.json'
    entry = {'sessionId': OLD_ID, 'projectPath': str(fx['project_root']), 'fullPath': str(old), 'fileMtime': 1, 'isSidechain': False}
    other = {**entry, 'sessionId': RECENT_ID, 'fullPath': str(project_dir / f'{RECENT_ID}.jsonl')}

    assert parse(_ctx(fx, old)).protected is False
    for document in (
        {},
        {'entries': []},
        {'entries': [other]},
        {'entries': [{'fullPath': str(project_dir.parent / 'elsewhere' / old.name)}]},
    ):
        index.write_text(json.dumps(document), encoding='utf-8')
        assert parse(_ctx(fx, old)).protected is False
    for document in (
        {'entries': [other, entry]},
        {'entries': [{'projectPath': str(fx['project_root']), 'fullPath': old.name}]},
        {'entries': [{'sessionId': OLD_ID}]},
        {'sessions': [{'sessionId': OLD_ID, 'projectPath': str(fx['project_root']), 'lastModified': 1}]},
    ):
        index.write_text(json.dumps(document), encoding='utf-8')
        session = parse(_ctx(fx, old))
        assert session.protected is True
        assert session.activity_ns == _ns(60)
    index.write_text(json.dumps({'entries': {'stale': True}}), encoding='utf-8')
    with pytest.raises(ValueError, match='claude_index_shape'):
        parse(_ctx(fx, old))


def test_manager_previews_and_deletes_only_stale_claude_transcripts(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    _stopped_runtime(fx)
    manager = HistoryManager(fx['project_root'], clock=_MutableClock(NOW))
    preview = manager.preview('agent1', 30, mode='age', provider='claude')
    assert preview['agent'] == 'agent1'
    candidates = preview['candidates']
    assert [item['provider'] for item in candidates] == ['claude']
    assert len(candidates) == 1
    assert SECRET not in json.dumps(preview)

    result = manager.cleanup(preview['preview_id'], [candidates[0]['id']])
    assert result['deleted_count'] == 1
    assert result['deleted_bytes'] == candidates[0]['size_bytes']
    assert not fx['claude_old'].exists()
    assert fx['claude_bound'].exists()
    assert fx['claude_recent'].exists()
    assert fx['claude_binding'].exists()
    # Other providers of the same agent are outside a provider-scoped cleanup.
    for key in ('old_primary', 'bound', 'recent'):
        assert fx[key].exists()


def test_manager_keeps_transcript_still_referenced_by_the_index(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    _stopped_runtime(fx)
    manager = HistoryManager(fx['project_root'], clock=_MutableClock(NOW))
    _write_index(fx['claude_project_dir'], fx['claude_recent'])
    unlisted = manager.preview('agent1', 30, mode='age', provider='claude')['candidates']
    assert len(unlisted) == 1
    _write_index(fx['claude_project_dir'], fx['claude_old'], fx['claude_recent'])
    assert manager.preview('agent1', 30, mode='age', provider='claude')['candidates'] == []
    assert fx['claude_old'].exists()


def test_manager_refuses_cleanup_once_the_index_lists_the_candidate(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    _stopped_runtime(fx)
    manager = HistoryManager(fx['project_root'], clock=_MutableClock(NOW))
    preview = manager.preview('agent1', 30, mode='age', provider='claude')
    candidates = preview['candidates']
    assert len(candidates) == 1
    _write_index(fx['claude_project_dir'], fx['claude_old'])
    with pytest.raises(RuntimeError):
        manager.cleanup(preview['preview_id'], [candidates[0]['id']])
    assert fx['claude_old'].exists()


def test_manager_keeps_session_that_spawned_a_subagent(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    _stopped_runtime(fx)
    project_dir: Path = fx['claude_project_dir']
    _write(
        project_dir / OLD_ID / 'subagents' / 'agent-a1.jsonl',
        _exchange(OLD_ID, fx['project_root'], 59, isSidechain=True),
        age_days=59,
    )
    manager = HistoryManager(fx['project_root'], clock=_MutableClock(NOW))
    assert manager.preview('agent1', 30, mode='age', provider='claude')['candidates'] == []
    assert fx['claude_old'].exists()


def test_manager_ignores_torn_subagent_transcript_of_bound_session(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    _stopped_runtime(fx)
    torn = _write(fx['claude_project_dir'] / BOUND_ID / 'subagents' / 'agent-a1.jsonl', ['{"parentUuid":null,"isSidechain":tr'], age_days=100)
    manager = HistoryManager(fx['project_root'], clock=_MutableClock(NOW))
    assert len(manager.preview('agent1', 30, mode='age', provider='claude')['candidates']) == 1
    assert torn.exists()


def test_manager_keeps_empty_transcript_without_blocking_the_group(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    _stopped_runtime(fx)
    # Claude Code creates <session-id>.jsonl when a session starts, before any message is logged.
    empty = _write(fx['claude_project_dir'] / f'{_sid(9)}.jsonl', [], age_days=90)
    manager = HistoryManager(fx['project_root'], clock=_MutableClock(NOW))
    preview = manager.preview('agent1', 30, mode='age', provider='claude')
    candidates = preview['candidates']
    assert len(candidates) == 1
    manager.cleanup(preview['preview_id'], [candidates[0]['id']])
    assert not fx['claude_old'].exists()
    assert empty.exists()


def test_manager_blocks_group_on_malformed_transcript(tmp_path: Path) -> None:
    fx = _claude_fixture(tmp_path)
    _stopped_runtime(fx)
    fx['claude_old'].write_text(json.dumps(_exchange(OLD_ID, fx['project_root'], 60)[0]) + '\n{not json\n', encoding='utf-8')
    manager = HistoryManager(fx['project_root'], clock=_MutableClock(NOW))
    with pytest.raises(RuntimeError, match='native_session_unverifiable'):
        manager.preview('agent1', 30, mode='age', provider='claude')
    assert fx['claude_old'].exists()
