"""Pi and OMP native journal cleanup through the public HistoryManager."""
from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path

import pytest

from cli.services.agent_history_cleanup import HistoryManager
from cli.services.agent_history_guards import FileVersion, TranscriptRecord, _provider_transcript_roots
from cli.services.history_native import NativeContext, NativeSession, timestamp_ns
from cli.services.history_pi import parse
from storage.paths import PathLayout
from test_agent_history_cleanup import NOW, _MutableClock, build_trusted_codex_history_fixture

PROVIDERS = ('pi', 'omp')
MARKER = 'CCB_HISTORY_CANARY_PI_5D1C'
BOUND = '019fdd2b-8362-7958-9e85-d0a5eed17084'
OLD = '019fdd1e-a08d-75b6-a64f-6ce980692624'
RECENT = '019fdc51-3c3a-7c21-9c0e-6a3f4b2d0003'
STUB = '019fdc52-0a11-7b3a-8a0e-1f2e3d4c0004'
PARENT = '019fdc53-1111-7111-8111-000000000001'
FORK = '019fdc54-2222-7222-8222-000000000002'
BRANCH = '019fdc55-3333-7333-8333-000000000003'
CONTINUATION = '019fdc56-4444-7444-8444-000000000004'
SECOND_PARENT = '019fdc57-5555-7555-8555-000000000005'
STALE = '019fdc58-6666-7666-8666-000000000006'
LIVE = '019fdc59-7777-7777-8777-000000000007'
TOUCHED = '019fdc5a-8888-7888-8888-000000000008'
REWRITTEN = '019fdc5b-9999-7999-8999-000000000009'
CHILD = '019fdc5c-aaaa-7aaa-8aaa-00000000000a'
GRANDCHILD = '019fdc5d-bbbb-7bbb-8bbb-00000000000b'


def _ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def _iso(stamp: datetime) -> str:
    return stamp.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _name(session_id: str, day: str = '2026-06-01') -> str:
    return f'{day}T00-00-00-000Z_{session_id}.jsonl'


def _bucket(project_root: Path) -> str:
    # Default-layout cwd bucket: the absolute cwd with separators mapped to '-'.
    return f'--{str(project_root)[1:].replace("/", "-")}--'


def _title_slot(title: str, stamp: datetime, **extra: object) -> dict[str, object]:
    # OMP's fixed 256-byte first line.
    slot: dict[str, object] = {'type': 'title', 'v': 1, 'title': title, 'updatedAt': _iso(stamp), 'pad': ''}
    slot.update(extra)
    slot['pad'] = ' ' * (256 - len((json.dumps(slot) + '\n').encode()))
    return slot


def _entry(stamp: datetime, role: str, text: str, entry_id: str, parent: str | None) -> dict[str, object]:
    return {
        'type': 'message', 'id': entry_id, 'parentId': parent, 'timestamp': _iso(stamp),
        'message': {'role': role, 'content': [{'type': 'text', 'text': text}], 'timestamp': int(stamp.timestamp() * 1000)},
    }


def _journal(
    session_id: str,
    cwd: Path,
    stamp: datetime,
    *,
    provider: str,
    header: dict[str, object] | None = None,
    body: list[dict[str, object]] | None = None,
    version: int | None = 3,
    title: dict[str, object] | bool | str = 'auto',
) -> str:
    lines: list[dict[str, object]] = []
    slot = provider == 'omp' if title == 'auto' else title
    if slot:
        lines.append(_title_slot(f'Title {session_id[-4:]}', stamp) if slot is True else slot)
    head: dict[str, object] = {'type': 'session', 'id': session_id, 'timestamp': _iso(stamp), 'cwd': str(cwd)}
    if version is not None:
        head['version'] = version
    head.update(header or {})
    lines.append(head)
    lines.extend(body if body is not None else [
        _entry(stamp, 'user', MARKER, 'aaa00001', None),
        _entry(stamp + timedelta(minutes=1), 'assistant', f'reply {MARKER}', 'aaa00002', 'aaa00001'),
    ])
    return ''.join(json.dumps(line) + '\n' for line in lines)


def _write(path: Path, text: str, stamp: datetime) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    os.utime(path, (stamp.timestamp(), stamp.timestamp()))
    return path


def _write_json(path: Path, payload: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + '\n', encoding='utf-8')
    return path


def _assert_no_path_leak(payload: object, *forbidden: object) -> None:
    rendered = json.dumps(payload, ensure_ascii=False)
    for token in forbidden:
        assert str(token) not in rendered, f'leaked {token!r} in {rendered}'


def _native_fixture(tmp_path: Path, provider: str) -> dict[str, object]:
    project_root = tmp_path / f'repo-{provider}'
    fx = build_trusted_codex_history_fixture(project_root)
    layout: PathLayout = fx['layout']
    state: Path = layout.agent_provider_state_dir('agent1', provider)
    sessions = state / 'sessions'
    bound = _write(sessions / _name(BOUND), _journal(BOUND, project_root, _ago(110), provider=provider), _ago(110))
    old = _write(sessions / _name(OLD), _journal(OLD, project_root, _ago(60), provider=provider), _ago(60))
    recent = _write(sessions / _name(RECENT), _journal(RECENT, project_root, _ago(2), provider=provider), _ago(2))
    binding = _write_json(
        layout.ccb_dir / f'.{provider}-agent1-session',
        {
            'agent_name': 'agent1',
            'ccb_project_id': fx['identity'].project_id,
            'work_dir': str(project_root),
            f'{provider}_session_id': BOUND,
            f'{provider}_session_path': str(bound),
        },
    )
    _write_json(
        layout.agent_runtime_path('agent1'),
        {
            'agent_name': 'agent1', 'state': 'stopped', 'desired_state': 'stopped', 'lifecycle_state': 'stopped',
            'reconcile_state': 'stopped', 'pane_state': None, 'pid': None, 'runtime_pid': None,
        },
    )
    _write_json(layout.ccbd_reload_drain_path, {'state': 'idle', 'items': []})
    return {
        **fx, 'provider': provider, 'state': state, 'sessions': sessions,
        'bound': bound, 'old': old, 'recent': recent, 'binding': binding,
        'manager': HistoryManager(project_root, clock=_MutableClock(NOW)),
    }


def _preview(fx: dict[str, object]) -> dict[str, object]:
    return fx['manager'].preview('agent1', 7, mode='age', provider=fx['provider'])


def _cleanup(fx: dict[str, object], preview: dict[str, object]) -> dict[str, object]:
    return fx['manager'].cleanup(preview['preview_id'], [item['id'] for item in preview['candidates']])


@pytest.mark.parametrize('provider', PROVIDERS)
def test_manager_deletes_only_stale_journals_from_every_session_root(tmp_path: Path, provider: str) -> None:
    fx = _native_fixture(tmp_path, provider)
    root: Path = fx['project_root']
    bucketed: list[Path] = []
    for index, (session_root, _kind) in enumerate(_provider_transcript_roots(fx['state'], provider)[1:]):
        session_id = f'019fdc5e-{index:04x}-7abc-8def-{index:012d}'
        bucketed.append(_write(
            session_root / _bucket(root) / _name(session_id, f'2026-04-0{index + 1}'),
            _journal(session_id, root, _ago(50 + index), provider=provider), _ago(50 + index),
        ))
    # A materialized session boundary: header only, never a conversation.
    stub = _write(fx['sessions'] / _name(STUB), _journal(STUB, root, _ago(90), provider=provider, body=[]), _ago(90))
    manager = fx['manager']
    row = next(item for item in manager.scan(provider=provider)['agents'] if item['agent'] == 'agent1')
    assert row['providers'] == [provider]
    assert row['windows']['7']['blocked_reason'] is None

    preview = manager.preview('agent1', 7, mode='age', provider=provider)
    candidates = preview['candidates']
    assert len(candidates) == 1 + len(bucketed)
    assert {item['provider'] for item in candidates} == {provider}
    summary = preview['provider_summary'][provider]
    assert (summary['protected_count'], summary['retained_count'], summary['candidate_count']) == (2, 1, len(candidates))
    _assert_no_path_leak(preview, root, MARKER)

    result = manager.cleanup(preview['preview_id'], [item['id'] for item in candidates])
    assert result['deleted_count'] == len(candidates)
    assert result['deleted_bytes'] == sum(item['size_bytes'] for item in candidates)
    assert not fx['old'].exists()
    assert not any(path.exists() for path in bucketed)
    for kept in (fx['bound'], fx['recent'], stub, fx['binding'], fx['old_primary']):
        assert kept.exists()
    _assert_no_path_leak(manager.audit_entries(), root, MARKER)


@pytest.mark.parametrize('provider', PROVIDERS)
def test_manager_keeps_journals_active_within_the_retention_window(tmp_path: Path, provider: str) -> None:
    fx = _native_fixture(tmp_path, provider)
    root: Path = fx['project_root']
    fx['old'].unlink()
    # Old file, but its conversation continued a day ago.
    _write(fx['sessions'] / _name(TOUCHED), _journal(TOUCHED, root, _ago(1), provider=provider), _ago(60))
    # Old conversation whose title slot was rewritten a day ago.
    _write(fx['sessions'] / _name(REWRITTEN), _journal(REWRITTEN, root, _ago(60), provider=provider), _ago(1))

    preview = _preview(fx)

    assert preview['candidates'] == []
    assert 'blocked_reason' not in preview['provider_summary'][provider]
    assert (fx['sessions'] / _name(TOUCHED)).exists()
    assert (fx['sessions'] / _name(REWRITTEN)).exists()


@pytest.mark.parametrize('provider', PROVIDERS)
def test_manager_keeps_forks_continuations_and_their_parents(tmp_path: Path, provider: str) -> None:
    fx = _native_fixture(tmp_path, provider)
    root: Path = fx['project_root']
    sessions: Path = fx['sessions']
    fx['old'].unlink()
    parent = _write(sessions / _name(PARENT), _journal(PARENT, root, _ago(100), provider=provider), _ago(100))
    second_parent = _write(
        sessions / _name(SECOND_PARENT, '2026-05-01'), _journal(SECOND_PARENT, root, _ago(95), provider=provider), _ago(95)
    )
    # ``/fork`` records the parent's id; a rewind/edit/retry branch records the parent's path.
    fork = _write(
        sessions / _name(FORK), _journal(FORK, root, _ago(90), provider=provider, header={'parentSession': PARENT, 'forkTrigger': 'fork'}),
        _ago(90),
    )
    branch = _write(
        sessions / _name(BRANCH),
        _journal(
            BRANCH, root, _ago(80), provider=provider,
            header={'parentSession': str(second_parent), 'forkTrigger': 'rewind', 'forkedAt': 'aaa00002', 'branchOf': SECOND_PARENT},
        ),
        _ago(80),
    )
    continuation = _write(
        sessions / _name(CONTINUATION),
        _journal(CONTINUATION, root, _ago(70), provider=provider, header={'parentSession': PARENT, 'continuationOf': PARENT}),
        _ago(70),
    )
    stale = _write(sessions / _name(STALE), _journal(STALE, root, _ago(65), provider=provider), _ago(65))

    preview = _preview(fx)

    assert len(preview['candidates']) == 1
    summary = preview['provider_summary'][provider]
    assert (summary['protected_count'], summary['retained_count'], summary['candidate_count']) == (6, 1, 1)
    _cleanup(fx, preview)
    assert not stale.exists()
    for kept in (parent, second_parent, fork, branch, continuation, fx['bound'], fx['recent']):
        assert kept.exists()


@pytest.mark.parametrize('provider', PROVIDERS)
def test_manager_never_deletes_journals_sharing_a_session_id(tmp_path: Path, provider: str) -> None:
    fx = _native_fixture(tmp_path, provider)
    root: Path = fx['project_root']
    sessions: Path = fx['sessions']
    fx['old'].unlink()
    twin = _write(sessions / _name(OLD, '2026-05-01'), _journal(OLD, root, _ago(50), provider=provider), _ago(50))
    original = _write(sessions / _name(OLD), _journal(OLD, root, _ago(60), provider=provider), _ago(60))
    stale = _write(sessions / _name(STALE), _journal(STALE, root, _ago(65), provider=provider), _ago(65))

    preview = _preview(fx)

    assert len(preview['candidates']) == 1
    _cleanup(fx, preview)
    assert not stale.exists()
    assert twin.exists()
    assert original.exists()


@pytest.mark.parametrize('provider', PROVIDERS)
def test_manager_keeps_parent_of_nested_subagent_transcripts(tmp_path: Path, provider: str) -> None:
    fx = _native_fixture(tmp_path, provider)
    root: Path = fx['project_root']
    sessions: Path = fx['sessions']
    fx['old'].unlink()
    parent = sessions / _name(PARENT)
    _write(parent, _journal(PARENT, root, _ago(100), provider=provider), _ago(100))
    init: dict[str, object] = {
        'type': 'session_init', 'id': 'init0001', 'parentId': None, 'timestamp': _iso(_ago(100)), 'task': 'explore',
        'tools': [], 'systemPrompt': [],
    }
    child = _write(
        sessions / parent.stem / 'ToolAsk.jsonl',
        _journal(CHILD, root, _ago(100), provider=provider, header={'parentSession': PARENT, 'forkTrigger': 'task'}, body=[init]),
        _ago(100),
    )
    grandchild = _write(sessions / parent.stem / 'ToolAsk' / 'Helper.jsonl', _journal(GRANDCHILD, root, _ago(99), provider=provider), _ago(99))
    stale = _write(sessions / _name(STALE), _journal(STALE, root, _ago(65), provider=provider), _ago(65))

    preview = _preview(fx)

    assert len(preview['candidates']) == 1
    assert preview['provider_summary'][provider]['protected_count'] == 4
    _cleanup(fx, preview)
    assert not stale.exists()
    assert parent.exists()
    assert child.exists()
    assert grandchild.exists()


@pytest.mark.parametrize('provider', PROVIDERS)
@pytest.mark.parametrize(
    'damage', ['arbitrary', 'not_json', 'foreign_cwd', 'bad_version', 'bad_lineage', 'bad_title_slot']
)
def test_manager_blocks_provider_group_on_unverifiable_journal(tmp_path: Path, provider: str, damage: str) -> None:
    fx = _native_fixture(tmp_path, provider)
    root: Path = fx['project_root']
    path: Path = fx['old']
    stamp = _ago(60)
    if damage == 'arbitrary':
        text = json.dumps({'type': 'log', 'event': 'not a session'}) + '\n'
    elif damage == 'not_json':
        text = '{not json\n'
    elif damage == 'foreign_cwd':
        text = _journal(OLD, tmp_path / 'other-project', stamp, provider=provider)
    elif damage == 'bad_version':
        text = _journal(OLD, root, stamp, provider=provider, header={'version': 9})
    elif damage == 'bad_lineage':
        text = _journal(OLD, root, stamp, provider=provider, header={'parentSession': 7})
    elif damage == 'bad_title_slot' and provider == 'omp':
        text = _journal(OLD, root, stamp, provider='omp', title=_title_slot('x', stamp, v=2))
    else:  # upstream Pi never writes a title slot before its header.
        text = _journal(OLD, root, stamp, provider='pi', title=_title_slot('foreign', stamp))
    _write(path, text, stamp)

    with pytest.raises(RuntimeError, match='native_session_unverifiable'):
        _preview(fx)
    assert path.exists()


@pytest.mark.parametrize('provider', PROVIDERS)
def test_manager_follows_latest_observed_exact_resume_path(tmp_path: Path, provider: str) -> None:
    fx = _native_fixture(tmp_path, provider)
    layout: PathLayout = fx['layout']
    state: Path = fx['state']
    live = _write(fx['sessions'] / _name(LIVE, '2026-05-01'), _journal(LIVE, fx['project_root'], _ago(30), provider=provider), _ago(30))
    launch = 'ccb-launch-1'
    token = hashlib.sha256(launch.encode()).hexdigest()[:16]
    runtime = layout.agent_provider_runtime_dir('agent1', provider)
    log = runtime / 'completion' / f'{provider}-pane-{token}.events.jsonl'
    observed = {'schema_version': 1, 'actor': 'agent1', 'launch_session_id': launch, 'runtime_instance_id': 'instance-1'}
    _write(
        log,
        ''.join(json.dumps(event) + '\n' for event in (
            {**observed, 'type': 'extension_ready', f'{provider}_session_id': BOUND, f'{provider}_session_path': str(fx['bound'])},
            {**observed, 'type': 'native_session', f'{provider}_session_id': LIVE, f'{provider}_session_path': str(live)},
        )),
        NOW,
    )
    _write_json(
        fx['binding'],
        {
            'ccb_session_id': launch,
            'agent_name': 'agent1',
            'provider': provider,
            'ccb_project_id': fx['identity'].project_id,
            'runtime_dir': str(runtime),
            'work_dir': str(fx['project_root']),
            'start_dir': str(fx['project_root']),
            'start_cmd': f'{provider} --session-dir managed',
            f'{provider}_state_dir': str(state),
            f'{provider}_home': str(state / 'home'),
            f'{provider}_data_dir': str(state / 'data'),
            f'{provider}_session_dir': str(fx['sessions']),
            f'{provider}_completion_event_log': str(log),
            f'{provider}_session_id': BOUND,
            f'{provider}_session_path': str(fx['bound']),
        },
    )

    preview = _preview(fx)

    # The observed session and the persisted reference both stay; only the superseded history goes.
    assert len(preview['candidates']) == 1
    _cleanup(fx, preview)
    assert not fx['old'].exists()
    assert live.exists()
    assert fx['bound'].exists()


@pytest.mark.parametrize('provider', PROVIDERS)
def test_manager_requires_bound_path_to_carry_the_bound_session(tmp_path: Path, provider: str) -> None:
    fx = _native_fixture(tmp_path, provider)
    document = json.loads(fx['binding'].read_text(encoding='utf-8'))
    document[f'{provider}_session_id'] = OLD
    _write_json(fx['binding'], document)

    with pytest.raises(RuntimeError, match='native_session_unverifiable'):
        _preview(fx)
    assert fx['bound'].exists()


@pytest.mark.parametrize('provider', PROVIDERS)
def test_manager_resolves_legacy_relative_bound_session_path(tmp_path: Path, provider: str) -> None:
    fx = _native_fixture(tmp_path, provider)
    document = json.loads(fx['binding'].read_text(encoding='utf-8'))
    # Older CCB records stored the native journal as a bare file name.
    document[f'{provider}_session_dir'] = str(fx['sessions'])
    document[f'{provider}_session_path'] = fx['bound'].name
    _write_json(fx['binding'], document)

    preview = _preview(fx)

    assert len(preview['candidates']) == 1
    _cleanup(fx, preview)
    assert fx['bound'].exists()
    assert not fx['old'].exists()


def _ctx(path: Path, provider: str, *, project_root: Path, state_dir: Path, binding: dict[str, object] | None = None) -> NativeContext:
    st = os.stat(path)
    version = FileVersion(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink)
    record = TranscriptRecord('agent1', provider, path, f'{provider}/sessions/{path.name}', st.st_size, st.st_mtime, version)
    return NativeContext(record, project_root, state_dir, binding or {})


def test_parse_reads_omp_title_slot_and_tracks_its_update(tmp_path: Path) -> None:
    root = tmp_path / 'repo'
    state = tmp_path / 'state'
    stamp = _ago(30)
    renamed = stamp + timedelta(hours=1)
    slot = _title_slot('Renamed', renamed, source='user')
    path = _write(state / 'sessions' / _name(OLD), _journal(OLD, root, stamp, provider='omp', title=slot), stamp)

    session = parse(_ctx(path, 'omp', project_root=root, state_dir=state))

    assert session == NativeSession(OLD, timestamp_ns(_iso(renamed)), (), False,
                                    message_ns=timestamp_ns(_iso(stamp + timedelta(minutes=1))))


def test_parse_rejects_invalid_or_misplaced_title_slot(tmp_path: Path) -> None:
    root = tmp_path / 'repo'
    state = tmp_path / 'state'
    stamp = _ago(30)
    cases = (
        ('omp', _journal(OLD, root, stamp, provider='omp', title=_title_slot('x', stamp, v=2)), 'omp_title_slot_invalid'),
        ('omp', _journal(OLD, root, stamp, provider='omp', title=_title_slot('x', stamp, source='agent')), 'omp_title_slot_invalid'),
        ('omp', _journal(OLD, root, stamp, provider='omp', body=[_title_slot('late', stamp)]), 'pi_session_header_misplaced'),
        ('pi', _journal(OLD, root, stamp, provider='pi', title=_title_slot('foreign', stamp)), 'pi_session_header_missing'),
    )
    for index, (provider, text, reason) in enumerate(cases):
        path = _write(state / 'sessions' / _name(OLD, f'2026-06-0{index + 1}'), text, stamp)
        with pytest.raises(ValueError, match=reason):
            parse(_ctx(path, provider, project_root=root, state_dir=state))


def test_parse_reports_fork_lineage_and_rejects_unresolvable_references(tmp_path: Path) -> None:
    root = tmp_path / 'repo'
    state = tmp_path / 'state'
    sessions = state / 'sessions'
    stamp = _ago(30)
    moved = str(sessions / _name(PARENT, '2026-05-01'))
    forked = _write(
        sessions / _name(OLD),
        _journal(
            OLD, root, stamp, provider='pi',
            header={
                'parentSession': PARENT, 'forkTrigger': 'fork', 'branchOf': FORK, 'continuationOf': PARENT,
                'forkedAt': 'aaa00002', 'previousSessionFiles': [moved, moved],
            },
        ),
        stamp,
    )
    branched = _write(
        sessions / _name(RECENT, '2026-05-02'),
        _journal(RECENT, root, stamp, provider='omp', header={'parentSession': moved, 'forkTrigger': 'rewind'}), stamp,
    )

    assert parse(_ctx(forked, 'pi', project_root=root, state_dir=state)) == NativeSession(
        OLD, timestamp_ns(_iso(stamp + timedelta(minutes=1))), (PARENT, FORK, moved), True,
        message_ns=timestamp_ns(_iso(stamp + timedelta(minutes=1))),
    )
    assert parse(_ctx(branched, 'omp', project_root=root, state_dir=state)).parents == (moved,)

    for index, header in enumerate((
        {'parentSession': 'sessions/parent.jsonl'}, {'branchOf': ''}, {'continuationOf': 5},
        {'previousSessionFiles': moved}, {'previousSessionFiles': ['relative/parent.jsonl']},
    )):
        path = _write(sessions / _name(STUB, f'2026-06-{index + 10:02d}'), _journal(STUB, root, stamp, provider='pi', header=header), stamp)
        with pytest.raises(ValueError, match='pi_lineage_invalid'):
            parse(_ctx(path, 'pi', project_root=root, state_dir=state))


def test_parse_marks_nested_transcripts_as_protected_sidechain(tmp_path: Path) -> None:
    root = tmp_path / 'repo'
    state = tmp_path / 'state'
    sessions = state / 'sessions'
    stamp = _ago(100)
    parent = sessions / _name(PARENT)
    child = _write(
        sessions / parent.stem / 'ToolAsk.jsonl',
        _journal(CHILD, root, stamp, provider='omp', header={'parentSession': PARENT, 'forkTrigger': 'task'}), stamp,
    )
    grandchild = _write(sessions / parent.stem / 'ToolAsk' / 'Helper.jsonl', _journal(GRANDCHILD, root, stamp, provider='omp'), stamp)
    # A journal inside a default-layout cwd bucket is still a top-level conversation.
    bucketed = _write(sessions / _bucket(root) / _name(OLD), _journal(OLD, root, stamp, provider='omp'), stamp)

    first = parse(_ctx(child, 'omp', project_root=root, state_dir=state))
    second = parse(_ctx(grandchild, 'omp', project_root=root, state_dir=state))

    assert first == NativeSession(first.session_id, None, (str(parent),), True)
    assert second == NativeSession(second.session_id, None, (str(parent), str(sessions / parent.stem / 'ToolAsk.jsonl')), True)
    assert first.session_id != second.session_id
    assert parse(_ctx(bucketed, 'omp', project_root=root, state_dir=state)) == NativeSession(
        OLD, timestamp_ns(_iso(stamp + timedelta(minutes=1))), (), False,
        message_ns=timestamp_ns(_iso(stamp + timedelta(minutes=1))),
    )


def test_parse_journals_without_timestamps_use_mtime_and_cwd_must_belong_to_the_project(tmp_path: Path) -> None:
    root = tmp_path / 'repo'
    state = tmp_path / 'state'
    sessions = state / 'sessions'
    stamp = _ago(30)

    def legacy(cwd: Path, name: str) -> Path:
        # A v1 journal: no version, no entry or header timestamps.
        body = [{'type': 'message', 'message': {'role': 'user', 'content': 'legacy prompt'}}]
        return _write(sessions / name, _journal(OLD, cwd, stamp, provider='pi', header={'timestamp': None}, body=body, version=None), stamp)

    plain = legacy(root, _name(OLD))
    foreign = legacy(tmp_path / 'other-project', _name(OLD, '2026-05-01'))
    worktree = legacy(state / 'data' / 'omp' / 'worktrees' / 'repo-abc', _name(OLD, '2026-05-02'))
    rootless = _write(sessions / _name(STUB), _journal(STUB, root, stamp, provider='pi', header={'cwd': ''}), stamp)

    assert parse(_ctx(plain, 'pi', project_root=root, state_dir=state)) == NativeSession(OLD, os.stat(plain).st_mtime_ns, (), False)
    with pytest.raises(ValueError, match='pi_foreign_project'):
        parse(_ctx(foreign, 'pi', project_root=root, state_dir=state))
    assert parse(_ctx(foreign, 'pi', project_root=root, state_dir=state, binding={'work_dir': str(tmp_path / 'other-project')})).session_id == OLD
    assert parse(_ctx(worktree, 'pi', project_root=root, state_dir=state)).session_id == OLD
    with pytest.raises(ValueError, match='pi_session_cwd_missing'):
        parse(_ctx(rootless, 'pi', project_root=root, state_dir=state))
