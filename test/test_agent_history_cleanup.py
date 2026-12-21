from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import cli.services.agent_history_cleanup as history_module
from cli.services.agent_history_cleanup import (
    ALLOWED_HISTORY_RETENTION_DAYS,
    DEFAULT_HISTORY_RETENTION_DAYS,
    HistoryManager,
)
from project.identity_store import ensure_project_identity
from storage.paths import PathLayout

NOW = datetime(2026, 8, 2, 12, 0, 0, tzinfo=timezone.utc)


class _MutableClock:
    def __init__(self, current: datetime = NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current

    def advance(self, *, seconds: float = 0.0, days: float = 0.0) -> None:
        self.current = self.current + timedelta(seconds=seconds, days=days)


def _write_codex_transcript(
    path: Path,
    *,
    session_id: str,
    cwd: Path,
    age_days: float,
    now: datetime = NOW,
    extra_meta: dict[str, object] | None = None,
    body_lines: tuple[str, ...] = ('{"type":"message","text":"sensitive-history-body"}',),
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {'id': session_id, 'cwd': str(cwd)}
    if extra_meta:
        payload.update(extra_meta)
    lines = [json.dumps({'type': 'session_meta', 'payload': payload}), *body_lines]
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    modified = (now - timedelta(days=age_days)).timestamp()
    os.utime(path, (modified, modified))
    return path


def _write_plain_at(path: Path, *, age_days: float, text: str = 'history\n', now: datetime = NOW) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    modified = (now - timedelta(days=age_days)).timestamp()
    os.utime(path, (modified, modified))
    return path


def _write_json(path: Path, payload: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + '\n', encoding='utf-8')
    return path


def build_trusted_codex_history_fixture(
    project_root: Path,
    *,
    agent: str = 'agent1',
    now: datetime = NOW,
    with_second_old: bool = False,
) -> dict[str, object]:
    """Build a minimal trusted, stopped isolated project fixture for Codex history tests."""
    project_root.mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    identity = ensure_project_identity(project_root)
    layout = PathLayout(project_root)
    codex_sessions = layout.agent_provider_state_dir(agent, 'codex') / 'home' / 'sessions'

    old_primary = _write_codex_transcript(
        codex_sessions / '2026/03/01/rollout-old-primary.jsonl',
        session_id='sid-old-primary',
        cwd=project_root,
        age_days=120,
        now=now,
    )
    old_secondary = None
    if with_second_old:
        old_secondary = _write_codex_transcript(
            codex_sessions / '2026/06/15/rollout-old-secondary.jsonl',
            session_id='sid-old-secondary',
            cwd=project_root,
            age_days=45,
            now=now,
        )
    bound = _write_codex_transcript(
        codex_sessions / '2026/04/01/rollout-bound.jsonl',
        session_id='sid-bound',
        cwd=project_root,
        age_days=110,
        now=now,
    )
    recent = _write_codex_transcript(
        codex_sessions / '2026/07/30/rollout-recent.jsonl',
        session_id='sid-recent',
        cwd=project_root,
        age_days=3,
        now=now,
    )
    session_file = _write_json(
        layout.ccb_dir / f'.codex-{agent}-session',
        {
            'agent_name': agent,
            'ccb_project_id': identity.project_id,
            'codex_session_id': 'sid-bound',
            'codex_session_path': str(bound),
            'codex_session_root': str(codex_sessions),
        },
    )
    return {
        'project_root': project_root,
        'identity': identity,
        'layout': layout,
        'sessions_root': codex_sessions,
        'session_file': session_file,
        'old_primary': old_primary,
        'old_secondary': old_secondary,
        'bound': bound,
        'recent': recent,
    }


def _assert_no_path_leak(payload: object, *forbidden: object) -> None:
    rendered = json.dumps(payload, ensure_ascii=False)
    for token in forbidden:
        text = str(token)
        if text:
            assert text not in rendered, f'leaked forbidden token {text!r} in {rendered}'


def test_legacy_unconfirmed_cleanup_api_removed() -> None:
    assert not hasattr(history_module, 'scan_agent_history')
    assert not hasattr(history_module, 'cleanup_agent_history')
    assert DEFAULT_HISTORY_RETENTION_DAYS == 30
    assert ALLOWED_HISTORY_RETENTION_DAYS == frozenset({7, 30, 90})


def test_trusted_stopped_codex_scan_preview_selective_cleanup_and_audit(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-trusted'
    sentinel = _write_plain_at(tmp_path / 'outside-sentinel.txt', age_days=200, text='sentinel\n')
    fx = build_trusted_codex_history_fixture(project_root, with_second_old=True)
    # Add a realistic stopped runtime.json matching ccb kill output and an empty reload-drain.json
    layout: PathLayout = fx['layout']
    _write_json(
        layout.agent_runtime_path('agent1'),
        {
            'agent_name': 'agent1',
            'state': 'stopped',
            'desired_state': 'stopped',
            'lifecycle_state': 'stopped',
            'reconcile_state': 'stopped',
            'pane_state': None,
            'pid': None,
            'runtime_pid': None,
        },
    )
    _write_json(layout.ccbd_reload_drain_path, {'state': 'idle', 'items': []})
    # Add a huge workspace file that must never be walked or counted
    _write_plain_at(project_root / 'workspace-huge.jsonl', age_days=200, text='W' * 4096)

    daemon_calls: list[str] = []

    def _recording_inspect(context):
        daemon_calls.append('inspect')
        from cli.services.daemon import inspect_daemon

        return inspect_daemon(context)

    clock = _MutableClock(NOW)
    manager = HistoryManager(project_root, clock=clock, inspect_daemon_fn=_recording_inspect)

    # 1. Single-pass scan aggregates 7/30/90 without calling inspect_daemon or creating startup.lock
    scan = manager.scan()
    assert daemon_calls == []
    assert not (layout.ccbd_dir / 'startup.lock').exists()
    assert scan['coverage'] == 'complete'
    assert scan['errors_by_reason'] == {}
    assert len(scan['agents']) == 1

    row = scan['agents'][0]
    assert row['agent'] == 'agent1'
    assert row['providers'] == ['codex']
    assert row['status'] == 'unmounted'
    assert row['history_count'] == 4
    assert set(row['windows']) == {'7', '30', '90'}
    assert row['windows']['7']['candidate_count'] == 2
    assert row['windows']['30']['candidate_count'] == 2
    assert row['windows']['90']['candidate_count'] == 1
    assert row['windows']['30']['blocked_reason'] is None
    for window in row['windows'].values():
        assert (
            window['protected_count'] + window['recent_count'] + window['candidate_count']
            == row['history_count']
        )
        assert (
            window['protected_bytes'] + window['recent_bytes'] + window['candidate_bytes']
            == row['history_bytes']
        )
    _assert_no_path_leak(scan, project_root, 'rollout-old-primary', 'sensitive-history-body')

    # 2. Preview single agent with 30d retention: no startup.lock or persisted preview files created
    preview = manager.preview('agent1', 30)
    assert len(daemon_calls) == 1
    assert not (layout.ccbd_dir / 'startup.lock').exists()
    assert preview['agent'] == 'agent1'
    assert preview['retention_days'] == 30
    assert preview['has_more'] is False
    assert len(preview['candidates']) == 2
    assert all(item['provider'] == 'codex' for item in preview['candidates'])
    _assert_no_path_leak(preview, project_root, 'rollout-old-primary', 'sensitive-history-body')

    # 3. Select ONLY the oldest candidate (120d) for deletion; keep the unselected 45d candidate
    selected_candidate = preview['candidates'][0]
    result = manager.cleanup(preview['preview_id'], [selected_candidate['id']])
    assert result['deleted_count'] == 1
    assert result['deleted_bytes'] == selected_candidate['size_bytes']
    assert result['skipped_count'] == 0
    assert result['bytes_note'] == 'logical_bytes_not_reclaimed_blocks'
    _assert_no_path_leak(result, project_root, 'rollout-old-primary', 'sensitive-history-body')

    assert not fx['old_primary'].exists()
    assert fx['old_secondary'].exists()
    assert fx['bound'].exists()
    assert fx['recent'].exists()
    assert sentinel.read_text(encoding='utf-8') == 'sentinel\n'

    # Audit log is path-free
    audit = manager.audit_entries()
    assert len(audit) == 1
    assert audit[0]['deleted_count'] == 1
    _assert_no_path_leak(audit, project_root, 'rollout-old-primary')

    # 4. Replaying consumed preview_id is rejected
    with pytest.raises(RuntimeError, match='preview_not_found'):
        manager.cleanup(preview['preview_id'], [selected_candidate['id']])


def test_untrusted_native_bindings_and_same_agent_protection_are_per_provider(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-omp-multi'
    fx = build_trusted_codex_history_fixture(project_root, agent='worker1')
    layout: PathLayout = fx['layout']

    # Add OMP sessions under the SAME agent name worker1
    omp_sessions = layout.agent_provider_state_dir('worker1', 'omp') / 'sessions'
    omp_old = _write_plain_at(
        omp_sessions / '2026-01-01_omp-old.jsonl',
        age_days=120,
        text='{"type":"title","v":1,"title":"t","updatedAt":"2026-01-01","pad":""}\n',
    )
    omp_recent = _write_plain_at(omp_sessions / '2026-07-31_omp-recent.jsonl', age_days=2, text='{}\n')

    # This OMP control lacks the project identity.
    omp_only_sessions = layout.agent_provider_state_dir('omp_only', 'omp') / 'sessions'
    omp_only_old = _write_plain_at(omp_only_sessions / 'old.jsonl', age_days=120, text='{}\n')
    omp_only_new = _write_plain_at(omp_only_sessions / 'new.jsonl', age_days=2, text='{}\n')
    _write_json(
        layout.ccb_dir / '.omp-omp_only-session',
        {'agent_name': 'omp_only', 'omp_session_id': 'omp-new', 'omp_session_path': str(omp_only_new)},
    )

    # The Claude agent has no control at all.
    claude_dir = layout.agent_provider_state_dir('claude_only', 'claude') / 'home/.claude/projects/demo'
    claude_old = _write_plain_at(claude_dir / 'old.jsonl', age_days=120, text='{}\n')
    _write_plain_at(claude_dir / 'recent.jsonl', age_days=2, text='{}\n')

    manager = HistoryManager(project_root, clock=_MutableClock(NOW))
    scan = manager.scan()
    rows = {row['agent']: row for row in scan['agents']}

    # worker1 has both codex and omp; only the 1 codex standalone old record is a candidate
    worker = rows['worker1']
    assert worker['providers'] == ['codex', 'omp']
    assert worker['history_count'] == 5
    assert worker['windows']['30']['candidate_count'] == 1
    assert worker['windows']['30']['blocked_reason'] is None

    # Neither agent can authorize deletion.
    assert rows['omp_only']['providers'] == ['omp']
    assert rows['omp_only']['history_count'] == 2
    assert rows['omp_only']['windows']['30']['candidate_count'] == 0
    assert rows['omp_only']['windows']['30']['blocked_reason'] == 'corrupt_session_binding'
    assert rows['claude_only']['windows']['30']['candidate_count'] == 0
    assert rows['claude_only']['windows']['30']['blocked_reason'] == 'missing_session_binding'

    # Preview on omp_only and claude_only is rejected
    with pytest.raises(RuntimeError, match='corrupt_session_binding'):
        manager.preview('omp_only', 30)
    with pytest.raises(RuntimeError, match='missing_session_binding'):
        manager.preview('claude_only', 30)

    # Preview on worker1 returns ONLY codex candidate; cleanup leaves all OMP files untouched
    preview = manager.preview('worker1', 30)
    assert len(preview['candidates']) == 1
    assert preview['candidates'][0]['provider'] == 'codex'
    manager.cleanup(preview['preview_id'], [preview['candidates'][0]['id']])
    assert not fx['old_primary'].exists()
    assert omp_old.exists()
    assert omp_recent.exists()
    assert omp_only_old.exists()
    assert claude_old.exists()


def test_untrusted_missing_or_conflicted_identity_allows_scan_only_and_blocks_preview(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-no-identity'
    layout = PathLayout(project_root)
    layout.ccb_dir.mkdir(parents=True)
    sessions = layout.agent_provider_state_dir('agent1', 'codex') / 'home/sessions'
    old_file = _write_codex_transcript(
        sessions / '2026/01/01/rollout-old.jsonl',
        session_id='sid-old',
        cwd=project_root,
        age_days=120,
    )
    bound_file = _write_codex_transcript(
        sessions / '2026/02/01/rollout-bound.jsonl',
        session_id='sid-bound',
        cwd=project_root,
        age_days=100,
    )
    _write_codex_transcript(
        sessions / '2026/07/30/rollout-recent.jsonl',
        session_id='sid-recent',
        cwd=project_root,
        age_days=2,
    )
    _write_json(
        layout.ccb_dir / '.codex-agent1-session',
        {'agent_name': 'agent1', 'codex_session_id': 'sid-bound', 'codex_session_path': str(bound_file)},
    )

    manager = HistoryManager(project_root, clock=_MutableClock(NOW))
    scan = manager.scan()
    assert scan['agents'][0]['history_count'] == 3
    assert scan['agents'][0]['windows']['30']['candidate_count'] == 0
    assert scan['agents'][0]['windows']['30']['blocked_reason'] == 'project_identity_missing'
    assert not (layout.ccb_dir / 'project.identity.json').exists()

    with pytest.raises(RuntimeError, match='project_identity_missing'):
        manager.preview('agent1', 30)
    assert old_file.exists()

    # Conflicted identity (copied from another existing project directory)
    other_root = tmp_path / 'other-existing-project'
    (other_root / '.ccb').mkdir(parents=True)
    ensure_project_identity(other_root)
    (layout.ccb_dir / 'project.identity.json').write_text(
        (other_root / '.ccb' / 'project.identity.json').read_text(encoding='utf-8'),
        encoding='utf-8',
    )
    conflict_scan = manager.scan()
    assert conflict_scan['agents'][0]['windows']['30']['blocked_reason'] == 'project_identity_conflict'
    with pytest.raises(RuntimeError, match='project_identity_conflict'):
        manager.preview('agent1', 30)

    # Relocated identity (recorded bound_root no longer exists)
    moved_payload = json.loads((layout.ccb_dir / 'project.identity.json').read_text(encoding='utf-8'))
    moved_payload['bound_root'] = str(tmp_path / 'removed-old-location')
    _write_json(layout.ccb_dir / 'project.identity.json', moved_payload)
    relocated_scan = manager.scan()
    assert relocated_scan['agents'][0]['windows']['30']['blocked_reason'] == 'project_identity_relocated'
    with pytest.raises(RuntimeError, match='project_identity_relocated'):
        manager.preview('agent1', 30)

def test_codex_protects_old_bindings_forks_subagents_and_archived_reverse_refs(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-lineage'
    fx = build_trusted_codex_history_fixture(project_root)
    sessions_root: Path = fx['sessions_root']
    codex_home = sessions_root.parent

    # 1. old_codex_session_id / old_codex_session_path MUST be protected (never ignored for old_ prefix)
    old_binding_target = _write_codex_transcript(
        sessions_root / '2026/01/01/rollout-old-binding.jsonl',
        session_id='sid-old-binding',
        cwd=project_root,
        age_days=140,
    )
    session_data = json.loads(fx['session_file'].read_text(encoding='utf-8'))
    session_data['old_codex_session_id'] = 'sid-old-binding'
    _write_json(fx['session_file'], session_data)

    # 2. Fork parent and child (forked_from_id) MUST both be protected
    fork_parent = _write_codex_transcript(
        sessions_root / '2026/01/05/rollout-fork-parent.jsonl',
        session_id='sid-fork-parent',
        cwd=project_root,
        age_days=135,
    )
    fork_child = _write_codex_transcript(
        sessions_root / '2026/01/06/rollout-fork-child.jsonl',
        session_id='sid-fork-child',
        cwd=project_root,
        age_days=134,
        extra_meta={'forked_from_id': 'sid-fork-parent'},
    )

    # 3. Subagent parent_thread_id MUST protect both subagent and parent
    sub_parent = _write_codex_transcript(
        sessions_root / '2026/01/10/rollout-sub-parent.jsonl',
        session_id='sid-sub-parent',
        cwd=project_root,
        age_days=130,
    )
    sub_child = _write_codex_transcript(
        sessions_root / '2026/01/11/rollout-sub-child.jsonl',
        session_id='sid-sub-child',
        cwd=project_root,
        age_days=129,
        extra_meta={
            'thread_source': 'subagent',
            'source': {'subagent': {'thread_spawn': {'parent_thread_id': 'sid-sub-parent'}}},
        },
    )

    # 4. Reverse reference from archived-sessions AND archived_sessions MUST protect targets
    arch_dash_target = _write_codex_transcript(
        sessions_root / '2026/01/15/rollout-arch-dash.jsonl',
        session_id='sid-arch-dash',
        cwd=project_root,
        age_days=128,
    )
    _write_codex_transcript(
        codex_home / 'archived-sessions/20260116-global/rollout-archived-1.jsonl',
        session_id='sid-archived-child-1',
        cwd=project_root,
        age_days=127,
        extra_meta={'forked_from_id': 'sid-arch-dash'},
    )

    arch_under_target = _write_codex_transcript(
        sessions_root / '2026/01/18/rollout-arch-under.jsonl',
        session_id='sid-arch-under',
        cwd=project_root,
        age_days=126,
    )
    _write_codex_transcript(
        codex_home / 'archived_sessions/rollout-archived-2.jsonl',
        session_id='sid-archived-child-2',
        cwd=project_root,
        age_days=125,
        extra_meta={
            'thread_source': 'subagent',
            'source': {'subagent': {'thread_spawn': {'parent_thread_id': 'sid-arch-under'}}},
        },
    )

    # 5. Cross-agent binding from agent2 pointing to an old transcript inside agent1
    cross_target = _write_codex_transcript(
        sessions_root / '2026/01/20/rollout-cross-ref.jsonl',
        session_id='sid-cross-ref',
        cwd=project_root,
        age_days=124,
    )
    agent2_sessions = fx['layout'].agent_provider_state_dir('agent2', 'codex') / 'home/sessions'
    agent2_bound = _write_codex_transcript(
        agent2_sessions / '2026/07/30/rollout-a2.jsonl',
        session_id='sid-a2-bound',
        cwd=project_root,
        age_days=2,
    )
    _write_json(
        fx['layout'].ccb_dir / '.codex-agent2-session',
        {
            'agent_name': 'agent2',
            'ccb_project_id': fx['identity'].project_id,
            'codex_session_id': 'sid-a2-bound',
            'codex_session_path': str(agent2_bound),
            'old_codex_session_path': str(cross_target),
        },
    )

    # 6. Restore reference in restore.json MUST protect referenced session
    restore_target = _write_codex_transcript(
        sessions_root / '2026/01/22/rollout-restore-ref.jsonl',
        session_id='sid-restore-ref',
        cwd=project_root,
        age_days=123,
    )
    _write_json(
        fx['layout'].agent_restore_path('agent1'),
        {'last_checkpoint': 'sid-restore-ref'},
    )

    session_before = fx['session_file'].read_text(encoding='utf-8')
    manager = HistoryManager(project_root, clock=_MutableClock(NOW))
    preview = manager.preview('agent1', 30)

    # Only the genuinely standalone old_primary transcript is eligible!
    assert len(preview['candidates']) == 1
    assert preview['candidates'][0]['size_bytes'] == fx['old_primary'].stat().st_size
    # Preview must NEVER invoke write-repair on .codex-agent1-session
    assert fx['session_file'].read_text(encoding='utf-8') == session_before

    manager.cleanup(preview['preview_id'], [preview['candidates'][0]['id']])
    assert not fx['old_primary'].exists()
    for kept in (
        old_binding_target,
        fork_parent,
        fork_child,
        sub_parent,
        sub_child,
        arch_dash_target,
        arch_under_target,
        cross_target,
        restore_target,
        fx['bound'],
        fx['recent'],
    ):
        assert kept.exists(), f'protected transcript must remain: {kept.name}'


def test_codex_fails_closed_on_corrupt_header_archive_or_missing_binding(tmp_path: Path) -> None:
    # 1. Corrupt/missing session_meta in sessions/
    repo1 = tmp_path / 'repo-bad-meta'
    fx1 = build_trusted_codex_history_fixture(repo1)
    _write_plain_at(
        fx1['sessions_root'] / '2026/01/01/rollout-corrupt.jsonl',
        age_days=100,
        text='{"type":"message","text":"no-header"}\n',
    )
    with pytest.raises(RuntimeError, match='codex_lineage_unverifiable'):
        HistoryManager(repo1, clock=_MutableClock(NOW)).preview('agent1', 30)

    # 2. Corrupt header in archived_sessions/
    repo2 = tmp_path / 'repo-bad-archive'
    fx2 = build_trusted_codex_history_fixture(repo2)
    _write_plain_at(
        fx2['sessions_root'].parent / 'archived_sessions/corrupt.jsonl',
        age_days=100,
        text='not-json\n',
    )
    with pytest.raises(RuntimeError, match='codex_archive_unverifiable'):
        HistoryManager(repo2, clock=_MutableClock(NOW)).preview('agent1', 30)

    # 3. Missing control session binding
    repo3 = tmp_path / 'repo-no-binding'
    fx3 = build_trusted_codex_history_fixture(repo3)
    fx3['session_file'].unlink()
    with pytest.raises(RuntimeError, match='missing_session_binding'):
        HistoryManager(repo3, clock=_MutableClock(NOW)).preview('agent1', 30)

    # 4. Corrupt control session binding
    repo4 = tmp_path / 'repo-corrupt-binding'
    fx4 = build_trusted_codex_history_fixture(repo4)
    fx4['session_file'].write_text('{bad json', encoding='utf-8')
    with pytest.raises(RuntimeError, match='corrupt_session_binding'):
        HistoryManager(repo4, clock=_MutableClock(NOW)).preview('agent1', 30)


def test_preview_rejects_running_daemon_active_agent_hibernation_and_pending_work(tmp_path: Path) -> None:
    # 1. Active daemon
    repo_daemon = tmp_path / 'repo-daemon'
    build_trusted_codex_history_fixture(repo_daemon)
    active_daemon = lambda _ctx: (
        None,
        None,
        SimpleNamespace(phase='mounted', desired_state='running', pid_alive=True, socket_connectable=True),
    )
    with pytest.raises(RuntimeError, match='daemon_running'):
        HistoryManager(repo_daemon, clock=_MutableClock(NOW), inspect_daemon_fn=active_daemon).preview('agent1', 30)

    # 2. Mounted/active agent runtime
    repo_agent = tmp_path / 'repo-agent-active'
    fx_agent = build_trusted_codex_history_fixture(repo_agent)
    _write_json(
        fx_agent['layout'].agent_runtime_path('agent1'),
        {'desired_state': 'mounted', 'pane_state': 'alive', 'state': 'idle'},
    )
    with pytest.raises(RuntimeError, match='agent_active'):
        HistoryManager(repo_agent, clock=_MutableClock(NOW)).preview('agent1', 30)

    # 3. Hibernation reference
    repo_hib = tmp_path / 'repo-hibernated'
    fx_hib = build_trusted_codex_history_fixture(repo_hib)
    _write_json(
        fx_hib['layout'].agent_runtime_path('agent1'),
        {'desired_state': 'stopped', 'state': 'hibernated', 'lifecycle_state': 'hibernated'},
    )
    with pytest.raises(RuntimeError, match='hibernation_reference_active'):
        HistoryManager(repo_hib, clock=_MutableClock(NOW)).preview('agent1', 30)

    # 4. Pending jobs.jsonl
    repo_jobs = tmp_path / 'repo-jobs'
    fx_jobs = build_trusted_codex_history_fixture(repo_jobs)
    _write_plain_at(
        fx_jobs['layout'].agent_jobs_path('agent1'),
        age_days=0,
        text='{"job_id":"job_1","status":"queued"}\n',
    )
    with pytest.raises(RuntimeError, match='pending_jobs_exist'):
        HistoryManager(repo_jobs, clock=_MutableClock(NOW)).preview('agent1', 30)

    # 5. Pending callback edge
    repo_cb = tmp_path / 'repo-callbacks'
    fx_cb = build_trusted_codex_history_fixture(repo_cb)
    _write_plain_at(
        fx_cb['layout'].ccbd_callback_edges_path,
        age_days=0,
        text='{"edge_id":"edge_1","state":"pending"}\n',
    )
    with pytest.raises(RuntimeError, match='pending_jobs_exist'):
        HistoryManager(repo_cb, clock=_MutableClock(NOW)).preview('agent1', 30)

    # 6. Active execution state file
    repo_exec = tmp_path / 'repo-exec'
    fx_exec = build_trusted_codex_history_fixture(repo_exec)
    _write_json(fx_exec['layout'].execution_state_path('job_1'), {'job_id': 'job_1'})
    with pytest.raises(RuntimeError, match='pending_jobs_exist'):
        HistoryManager(repo_exec, clock=_MutableClock(NOW)).preview('agent1', 30)


def test_cleanup_rejects_expired_replaced_missing_drifted_and_cross_project_previews(tmp_path: Path) -> None:
    # 1. Expired preview
    repo_exp = tmp_path / 'repo-exp'
    fx_exp = build_trusted_codex_history_fixture(repo_exp)
    clock = _MutableClock(NOW)
    mgr_exp = HistoryManager(repo_exp, clock=clock, preview_ttl_s=30.0)
    prev_exp = mgr_exp.preview('agent1', 30)
    clock.advance(seconds=31.0)
    with pytest.raises(RuntimeError, match='preview_expired'):
        mgr_exp.cleanup(prev_exp['preview_id'], [prev_exp['candidates'][0]['id']])
    assert fx_exp['old_primary'].exists()

    # 2. Same-size same-mtime file replacement (different inode / content)
    repo_rep = tmp_path / 'repo-rep'
    fx_rep = build_trusted_codex_history_fixture(repo_rep)
    mgr_rep = HistoryManager(repo_rep, clock=_MutableClock(NOW))
    prev_rep = mgr_rep.preview('agent1', 30)
    old_path: Path = fx_rep['old_primary']
    orig_stat = old_path.stat()
    orig_bytes = old_path.read_bytes()
    replacement = orig_bytes.replace(b'sensitive-history-body', b'REPLACED-history-body!')
    assert len(replacement) == len(orig_bytes)
    tmp_swap = old_path.with_name('swap.tmp')
    tmp_swap.write_bytes(replacement)
    os.utime(tmp_swap, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
    tmp_swap.replace(old_path)
    with pytest.raises(RuntimeError, match='candidate_modified_or_missing'):
        mgr_rep.cleanup(prev_rep['preview_id'], [prev_rep['candidates'][0]['id']])
    assert old_path.exists()

    # 3. Missing candidate between preview and cleanup
    repo_miss = tmp_path / 'repo-miss'
    fx_miss = build_trusted_codex_history_fixture(repo_miss)
    mgr_miss = HistoryManager(repo_miss, clock=_MutableClock(NOW))
    prev_miss = mgr_miss.preview('agent1', 30)
    fx_miss['old_primary'].unlink()
    with pytest.raises(RuntimeError, match='candidate_modified_or_missing'):
        mgr_miss.cleanup(prev_miss['preview_id'], [prev_miss['candidates'][0]['id']])

    # 4. Preflight drift: new old transcript added after preview
    repo_drift = tmp_path / 'repo-drift'
    fx_drift = build_trusted_codex_history_fixture(repo_drift)
    mgr_drift = HistoryManager(repo_drift, clock=_MutableClock(NOW))
    prev_drift = mgr_drift.preview('agent1', 30)
    _write_codex_transcript(
        fx_drift['sessions_root'] / '2026/02/15/rollout-new-old.jsonl',
        session_id='sid-new-old',
        cwd=repo_drift,
        age_days=100,
    )
    with pytest.raises(RuntimeError, match='preview_preflight_changed'):
        mgr_drift.cleanup(prev_drift['preview_id'], [prev_drift['candidates'][0]['id']])
    assert fx_drift['old_primary'].exists()

    # 5. Binding switched to candidate between preview and cleanup
    repo_bind = tmp_path / 'repo-rebind'
    fx_bind = build_trusted_codex_history_fixture(repo_bind)
    mgr_bind = HistoryManager(repo_bind, clock=_MutableClock(NOW))
    prev_bind = mgr_bind.preview('agent1', 30)
    rebound = json.loads(fx_bind['session_file'].read_text(encoding='utf-8'))
    rebound['codex_session_id'] = 'sid-old-primary'
    rebound['codex_session_path'] = str(fx_bind['old_primary'])
    _write_json(fx_bind['session_file'], rebound)
    with pytest.raises(RuntimeError, match='candidate_modified_or_missing|preview_preflight_changed'):
        mgr_bind.cleanup(prev_bind['preview_id'], [prev_bind['candidates'][0]['id']])
    assert fx_bind['old_primary'].exists()

    # 6. Cross-project preview isolation & identity swap
    repo_a = tmp_path / 'repo-a'
    repo_b = tmp_path / 'repo-b'
    fx_a = build_trusted_codex_history_fixture(repo_a)
    build_trusted_codex_history_fixture(repo_b)
    mgr_a = HistoryManager(repo_a, clock=_MutableClock(NOW))
    mgr_b = HistoryManager(repo_b, clock=_MutableClock(NOW))
    prev_a = mgr_a.preview('agent1', 30)
    with pytest.raises(RuntimeError, match='preview_not_found'):
        mgr_b.cleanup(prev_a['preview_id'], [prev_a['candidates'][0]['id']])
    # Swap identity file in repo_a to a different valid project_id bound to repo_a
    id_path = fx_a['layout'].ccb_dir / 'project.identity.json'
    id_payload = json.loads(id_path.read_text(encoding='utf-8'))
    id_payload['project_id'] = 'f' * 64
    _write_json(id_path, id_payload)
    with pytest.raises(RuntimeError, match='project_binding_mismatch'):
        mgr_a.cleanup(prev_a['preview_id'], [prev_a['candidates'][0]['id']])
    assert fx_a['old_primary'].exists()


def test_fixed_cutoff_and_bounded_batch_and_symlink_escape_blocked(tmp_path: Path) -> None:
    # 1. Fixed cutoff: a borderline transcript crossing now-30d during preview TTL does not invalidate valid cleanup
    repo_cut = tmp_path / 'repo-cutoff'
    fx_cut = build_trusted_codex_history_fixture(repo_cut)
    borderline = _write_codex_transcript(
        fx_cut['sessions_root'] / '2026/07/03/rollout-borderline.jsonl',
        session_id='sid-borderline',
        cwd=repo_cut,
        age_days=29.9999,
        now=NOW,
    )
    clock = _MutableClock(NOW)
    mgr_cut = HistoryManager(repo_cut, clock=clock, preview_ttl_s=120.0)
    prev_cut = mgr_cut.preview('agent1', 30)
    assert len(prev_cut['candidates']) == 1
    clock.advance(seconds=30.0)  # borderline is now >30d relative to clock, but > fixed cutoff_epoch
    cleaned = mgr_cut.cleanup(prev_cut['preview_id'], [prev_cut['candidates'][0]['id']])
    assert cleaned['deleted_count'] == 1
    assert not fx_cut['old_primary'].exists()
    assert borderline.exists()

    # 2. Bounded batch size (has_more=True)
    repo_batch = tmp_path / 'repo-batch'
    fx_batch = build_trusted_codex_history_fixture(repo_batch, with_second_old=True)
    _write_codex_transcript(
        fx_batch['sessions_root'] / '2026/04/15/rollout-old-third.jsonl',
        session_id='sid-old-third',
        cwd=repo_batch,
        age_days=95,
    )
    mgr_batch = HistoryManager(repo_batch, clock=_MutableClock(NOW), max_candidates=2)
    prev_batch = mgr_batch.preview('agent1', 30)
    assert len(prev_batch['candidates']) == 2
    assert prev_batch['has_more'] is True

    # 3. Symlink swap between preview and cleanup never touches outside sentinel
    repo_sym = tmp_path / 'repo-symlink'
    fx_sym = build_trusted_codex_history_fixture(repo_sym)
    outside = _write_plain_at(tmp_path / 'outside-target.jsonl', age_days=200, text='outside-keep\n')
    mgr_sym = HistoryManager(repo_sym, clock=_MutableClock(NOW))
    prev_sym = mgr_sym.preview('agent1', 30)
    fx_sym['old_primary'].unlink()
    os.symlink(outside, fx_sym['old_primary'])
    with pytest.raises(RuntimeError, match='symlink_detected'):
        mgr_sym.cleanup(prev_sym['preview_id'], [prev_sym['candidates'][0]['id']])
    assert outside.exists()
    assert outside.read_text(encoding='utf-8') == 'outside-keep\n'


@pytest.mark.parametrize('bad_retention', [0, 1, 14, 365, True, False, '30', None])
def test_invalid_inputs_raise_value_error(bad_retention: object, tmp_path: Path) -> None:
    repo = tmp_path / 'repo-invalid'
    build_trusted_codex_history_fixture(repo)
    manager = HistoryManager(repo, clock=_MutableClock(NOW))

    with pytest.raises(ValueError, match='invalid_retention_days'):
        manager.preview('agent1', bad_retention)  # type: ignore[arg-type]

    for bad_agent in ('', 'all', '../escape', 'agent/sub', None):
        with pytest.raises(ValueError, match='invalid_agent'):
            manager.preview(bad_agent, 30)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match='unknown_agent'):
        manager.preview('nonexistent', 30)

    with pytest.raises(ValueError, match='invalid_preview_id'):
        manager.cleanup('', ['cand-1'])

    with pytest.raises(ValueError, match='invalid_candidate_ids'):
        manager.cleanup('prev-1', [])

    with pytest.raises(ValueError, match='invalid_candidate_ids'):
        manager.cleanup('prev-1', ['cand-1', 'cand-1'])


def test_hardlinks_tied_newest_and_platform_guard_and_locked_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cli.services.agent_history_guards as guards_module

    # 1. Hard-linked transcript is never a candidate and post-preview hardlink is rejected
    repo_hl = tmp_path / 'repo-hardlink'
    fx_hl = build_trusted_codex_history_fixture(repo_hl, with_second_old=True)
    ext_link = tmp_path / 'external-hardlink.jsonl'
    os.link(fx_hl['old_primary'], ext_link)
    mgr_hl = HistoryManager(repo_hl, clock=_MutableClock(NOW))
    scan_hl = mgr_hl.scan()
    assert scan_hl['agents'][0]['windows']['30']['candidate_count'] == 1
    prev_hl = mgr_hl.preview('agent1', 30)
    assert len(prev_hl['candidates']) == 1
    assert prev_hl['candidates'][0]['size_bytes'] == fx_hl['old_secondary'].stat().st_size
    # Add hard link to the previewed secondary candidate before cleanup -> rejected
    ext_link_2 = tmp_path / 'external-hardlink-2.jsonl'
    os.link(fx_hl['old_secondary'], ext_link_2)
    with pytest.raises(RuntimeError, match='candidate_modified_or_missing|hardlink_not_allowed'):
        mgr_hl.cleanup(prev_hl['preview_id'], [prev_hl['candidates'][0]['id']])
    assert fx_hl['old_primary'].exists()
    assert fx_hl['old_secondary'].exists()

    # 2. Same-mtime newest tie protects ALL tied newest transcripts
    repo_tie = tmp_path / 'repo-tie'
    fx_tie = build_trusted_codex_history_fixture(repo_tie)
    fx_tie['recent'].unlink()
    tie_ts = (NOW - timedelta(days=95)).timestamp()
    tie_a = _write_codex_transcript(
        fx_tie['sessions_root'] / '2026/05/01/rollout-tie-a.jsonl',
        session_id='sid-tie-a',
        cwd=repo_tie,
        age_days=95,
    )
    tie_b = _write_codex_transcript(
        fx_tie['sessions_root'] / '2026/05/01/rollout-tie-b.jsonl',
        session_id='sid-tie-b',
        cwd=repo_tie,
        age_days=95,
    )
    os.utime(tie_a, (tie_ts, tie_ts))
    os.utime(tie_b, (tie_ts, tie_ts))
    mgr_tie = HistoryManager(repo_tie, clock=_MutableClock(NOW))
    tie_prev = mgr_tie.preview('agent1', 30)
    # Only old_primary (120d) is eligible; BOTH 95d tied newest transcripts stay protected
    assert len(tie_prev['candidates']) == 1
    mgr_tie.cleanup(tie_prev['preview_id'], [tie_prev['candidates'][0]['id']])
    assert tie_a.exists()
    assert tie_b.exists()

    # 3. Missing dir_fd/O_NOFOLLOW platform support blocks writes with zero path.unlink fallback
    repo_plat = tmp_path / 'repo-platform'
    fx_plat = build_trusted_codex_history_fixture(repo_plat)
    monkeypatch.setattr(guards_module, 'supports_safe_dir_fd_unlink', lambda: False)
    with pytest.raises(RuntimeError, match='platform_unsupported'):
        HistoryManager(repo_plat, clock=_MutableClock(NOW)).preview('agent1', 30)
    assert fx_plat['old_primary'].exists()
    monkeypatch.undo()

    # 4. TTL re-checked inside startup.lock
    repo_ttl = tmp_path / 'repo-locked-ttl'
    fx_ttl = build_trusted_codex_history_fixture(repo_ttl)
    clock = _MutableClock(NOW)
    mgr_ttl = HistoryManager(repo_ttl, clock=clock, preview_ttl_s=30.0)
    prev_ttl = mgr_ttl.preview('agent1', 30)
    orig_file_lock = history_module.file_lock

    from contextlib import contextmanager

    @contextmanager
    def _advancing_lock(path: Path):
        with orig_file_lock(path):
            clock.advance(seconds=31.0)
            yield

    monkeypatch.setattr(history_module, 'file_lock', _advancing_lock)
    with pytest.raises(RuntimeError, match='preview_expired'):
        mgr_ttl.cleanup(prev_ttl['preview_id'], [prev_ttl['candidates'][0]['id']])
    assert fx_ttl['old_primary'].exists()


def test_unknown_ledger_states_indirect_symlinks_and_binding_mismatch_fail_closed(tmp_path: Path) -> None:
    # 1. Unknown job status fails closed (not treated as terminal)
    repo_u = tmp_path / 'repo-unknown-job'
    fx_u = build_trusted_codex_history_fixture(repo_u)
    _write_plain_at(
        fx_u['layout'].agent_jobs_path('agent1'),
        age_days=0,
        text='{"job_id":"job_1","status":"in_flight_custom"}\n',
    )
    with pytest.raises(RuntimeError, match='pending_jobs_exist'):
        HistoryManager(repo_u, clock=_MutableClock(NOW)).preview('agent1', 30)

    # 2. Unknown callback state fails closed
    repo_cb = tmp_path / 'repo-unknown-cb'
    fx_cb = build_trusted_codex_history_fixture(repo_cb)
    _write_plain_at(
        fx_cb['layout'].ccbd_callback_edges_path,
        age_days=0,
        text='{"edge_id":"edge_1","state":"unknown_future_state"}\n',
    )
    with pytest.raises(RuntimeError, match='pending_jobs_exist'):
        HistoryManager(repo_cb, clock=_MutableClock(NOW)).preview('agent1', 30)

    # 3. Indirect symlink on ccbd/callbacks/ fails closed
    repo_sym_cb = tmp_path / 'repo-sym-cb'
    fx_sym_cb = build_trusted_codex_history_fixture(repo_sym_cb)
    ext_cb = tmp_path / 'external-callbacks'
    ext_cb.mkdir()
    fx_sym_cb['layout'].ccbd_dir.mkdir(parents=True, exist_ok=True)
    os.symlink(ext_cb, fx_sym_cb['layout'].ccbd_dir / 'callbacks')
    with pytest.raises(RuntimeError, match='symlink_detected'):
        HistoryManager(repo_sym_cb, clock=_MutableClock(NOW)).preview('agent1', 30)

    # 4. Indirect symlink on ccbd/ fails closed
    repo_sym_ccbd = tmp_path / 'repo-sym-ccbd'
    fx_sym_ccbd = build_trusted_codex_history_fixture(repo_sym_ccbd)
    ext_ccbd = tmp_path / 'external-ccbd'
    ext_ccbd.mkdir()
    os.symlink(ext_ccbd, fx_sym_ccbd['layout'].ccbd_dir)
    with pytest.raises(RuntimeError, match='symlink_detected'):
        HistoryManager(repo_sym_ccbd, clock=_MutableClock(NOW)).preview('agent1', 30)

    # 5. Missing ccb_project_id or agent_name in Codex binding fails closed
    repo_bind = tmp_path / 'repo-missing-project-id'
    fx_bind = build_trusted_codex_history_fixture(repo_bind)
    data = json.loads(fx_bind['session_file'].read_text(encoding='utf-8'))
    data.pop('ccb_project_id')
    _write_json(fx_bind['session_file'], data)
    with pytest.raises(RuntimeError, match='corrupt_session_binding'):
        HistoryManager(repo_bind, clock=_MutableClock(NOW)).preview('agent1', 30)

    # 6. Corrupt sibling metadata (protected.errors_by_reason) fails closed
    repo_err = tmp_path / 'repo-corrupt-sibling'
    fx_err = build_trusted_codex_history_fixture(repo_err)
    (fx_err['layout'].ccb_dir / '.omp-agent2-session').write_text('{corrupt', encoding='utf-8')
    with pytest.raises(RuntimeError, match='corrupt_session_binding'):
        HistoryManager(repo_err, clock=_MutableClock(NOW)).preview('agent1', 30)

    # 7. Unknown agent lifecycle state fails closed
    repo_lc = tmp_path / 'repo-unknown-lifecycle'
    fx_lc = build_trusted_codex_history_fixture(repo_lc)
    _write_json(
        fx_lc['layout'].runtime_state_root / 'runtime' / 'agents' / 'agent1' / 'lifecycle.json',
        {'state': 'migrating_unknown'},
    )
    with pytest.raises(RuntimeError, match='agent_active'):
        HistoryManager(repo_lc, clock=_MutableClock(NOW)).preview('agent1', 30)


@pytest.mark.parametrize('fault', ['empty_runtime', 'foreign_lease', 'unknown_job', 'missing_parent', 'bad_id'])
def test_ambiguous_state_never_grants_deletion(tmp_path: Path, fault: str) -> None:
    root = tmp_path / 'ambiguous'
    fx = build_trusted_codex_history_fixture(root)
    layout = fx['layout']
    if fault == 'empty_runtime':
        _write_json(layout.agent_runtime_path('agent1'), {})
    elif fault == 'foreign_lease':
        _write_json(layout.ccbd_lease_path, {'project_id': 'foreign', 'mount_state': 'unmounted'})
    elif fault == 'unknown_job':
        _write_plain_at(layout.agent_jobs_path('agent1'), age_days=0, text='{"job_id":"job_1","status":"terminal"}\n')
    else:
        extra = {'thread_source': 'subagent'} if fault == 'missing_parent' else {'id': ['invalid']}
        _write_codex_transcript(fx['recent'], session_id='recent', cwd=root, age_days=2, extra_meta=extra)
    with pytest.raises(RuntimeError, match='agent_state_corrupt|daemon_inspection_failed|pending_jobs_exist|codex_lineage_unverifiable'):
        HistoryManager(root, clock=_MutableClock(NOW)).preview('agent1', 30)
    assert fx['old_primary'].exists()


def test_mid_batch_failure_reports_each_item_and_consumes_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / 'partial'
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    middle = _write_codex_transcript(fx['sessions_root'] / 'rollout-middle.jsonl', session_id='middle', cwd=root, age_days=60)
    manager = HistoryManager(root, clock=_MutableClock(NOW))
    preview = manager.preview('agent1', 30)
    selected = [item['id'] for item in preview['candidates']]
    unlink = history_module.safe_unlink_verified

    def fail_middle(parent, path, version, digest):
        return (False, 'delete_failed') if path == middle else unlink(parent, path, version, digest)

    monkeypatch.setattr(history_module, 'safe_unlink_verified', fail_middle)
    result = manager.cleanup(preview['preview_id'], selected)
    assert [item['outcome'] for item in result['audit']] == ['deleted', 'failed', 'unprocessed']
    assert not fx['old_primary'].exists() and middle.exists() and fx['old_secondary'].exists()
    with pytest.raises(RuntimeError, match='preview_not_found'):
        manager.cleanup(preview['preview_id'], selected)


def test_week_old_histories_keep_latest_per_agent_and_provider(tmp_path: Path) -> None:
    root = tmp_path / 'old'
    first, second = [build_trusted_codex_history_fixture(root, agent=name) for name in ('one', 'two')]
    _write_codex_transcript(first['recent'], session_id='sid-recent', cwd=root, age_days=60)
    omp = _write_plain_at(first['layout'].agent_provider_state_dir('one', 'omp') / 'sessions/new.jsonl', age_days=1)
    manager = HistoryManager(root, clock=_MutableClock(NOW + timedelta(days=10)))
    scan = manager.scan(mode='age', retention_days=7, provider='codex')
    assert scan['available_providers'] == ['codex', 'omp']
    assert [(row['agent'], row['history_count'], row['selection']['candidate_count']) for row in scan['agents']] == [
        ('one', 3, 1), ('two', 3, 1),
    ]
    assert manager.scan(provider='omp')['agents'][0]['selection']['blocked_reason'] == 'missing_session_binding'
    with pytest.raises(RuntimeError, match='missing_session_binding'):
        manager.preview('one', 7, mode='age', provider='omp')
    previews = [manager.preview(name, 7, mode='age') for name in ('one', 'two')]
    for preview, fx in zip(previews, (first, second)):
        assert not preview['latest_included']
        manager.cleanup(preview['preview_id'], [item['id'] for item in preview['candidates']])
        assert not fx['old_primary'].exists() and fx['recent'].exists() and fx['bound'].exists()
        assert manager.preview(preview['agent'], 7)['candidates'] == []
    assert omp.exists()


@pytest.mark.parametrize(('mode', 'days'), [('age', 14), ('count', 0)])
def test_retention_counts_distinct_sessions_and_keeps_boundary_ties(tmp_path: Path, mode: str, days: int) -> None:
    root = tmp_path / mode
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    copy = _write_codex_transcript(fx['sessions_root'] / 'rollout-copy.jsonl', session_id='sid-recent', cwd=root, age_days=4)
    tie = _write_codex_transcript(fx['sessions_root'] / 'rollout-tie.jsonl', session_id='tie', cwd=root, age_days=45)
    manager = HistoryManager(root, clock=_MutableClock())
    preview = manager.preview('agent1', days, mode=mode, keep_last=2)
    assert preview['retained_count'] == 5
    manager.cleanup(preview['preview_id'], [item['id'] for item in preview['candidates']])
    assert not fx['old_primary'].exists()
    assert all(path.exists() for path in (fx['bound'], fx['recent'], copy, fx['old_secondary'], tie))


def test_latest_message_survives_touched_old_and_empty_new_rollouts(tmp_path: Path) -> None:
    root = tmp_path / 'activity'
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    for key, sid, modified, activity in [('recent', 'sid-recent', 60, 35), ('old_primary', 'sid-old-primary', 10, 120)]:
        event = {'type': 'event_msg', 'timestamp': (NOW - timedelta(days=activity)).isoformat(),
                 'payload': {'type': 'user_message', 'message': 'hello'}}
        _write_codex_transcript(fx[key], session_id=sid, cwd=root, age_days=modified, body_lines=(json.dumps(event),))
    _write_codex_transcript(fx['sessions_root'] / 'rollout-empty.jsonl', session_id='empty', cwd=root, age_days=1, body_lines=())
    manager = HistoryManager(root, clock=_MutableClock())
    preview = manager.preview('agent1', 7, mode='age')
    manager.cleanup(preview['preview_id'], [item['id'] for item in preview['candidates']])
    assert fx['recent'].exists() and not fx['old_secondary'].exists()


def test_clear_requires_matching_boolean_complete_selection_and_fresh_review(tmp_path: Path) -> None:
    root = tmp_path / 'confirm'
    fx = build_trusted_codex_history_fixture(root)
    manager = HistoryManager(root, clock=_MutableClock())
    for confirm, subset in [(False, False), (1, False), (True, True)]:
        review = manager.preview('agent1', 0, mode='clear_all', keep_last=0)
        ids = [item['id'] for item in review['candidates']]
        with pytest.raises(ValueError, match='history_incomplete_selection' if subset else 'history_confirmation_mismatch'):
            manager.cleanup(review['preview_id'], ids[:1] if subset else ids, confirm_clear_all=confirm)
        with pytest.raises(RuntimeError, match='preview_not_found'):
            manager.cleanup(review['preview_id'], ids, confirm_clear_all=True)
    stale = manager.preview('agent1', 0, mode='clear_all', keep_last=0)
    normal = manager.preview('agent1', 0, mode='count', keep_last=1)
    with pytest.raises(RuntimeError, match='preview_not_found'):
        manager.cleanup(stale['preview_id'], [i['id'] for i in stale['candidates']], confirm_clear_all=True)
    with pytest.raises(ValueError, match='history_confirmation_mismatch'):
        manager.cleanup(normal['preview_id'], [i['id'] for i in normal['candidates']], confirm_clear_all=True)
    with pytest.raises(RuntimeError, match='history_clear_limit'):
        HistoryManager(root, clock=_MutableClock(), max_candidates=1).preview('agent1', 0, mode='clear_all', keep_last=0)
    assert fx['recent'].exists() and fx['old_primary'].exists()


def test_clear_last_removes_latest_but_not_binding_forks_or_stats_only(tmp_path: Path) -> None:
    root = tmp_path / 'clear'
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    child = _write_codex_transcript(fx['sessions_root'] / 'rollout-child.jsonl', session_id='child', cwd=root,
                                    age_days=80, extra_meta={'forked_from_id': 'sid-old-primary'})
    omp = _write_plain_at(fx['layout'].agent_provider_state_dir('agent1', 'omp') / 'sessions/old.jsonl', age_days=120)
    manager = HistoryManager(root, clock=_MutableClock())
    review = manager.preview('agent1', 0, mode='clear_all', keep_last=0)
    assert review['latest_included'] and review['retained_count'] == 4
    assert [item['latest'] for item in review['candidates']] == [False, True]
    ids = [item['id'] for item in review['candidates']]
    result = manager.cleanup(review['preview_id'], ids[::-1], confirm_clear_all=True)
    assert result['deleted_count'] == 2
    assert not fx['recent'].exists() and not fx['old_secondary'].exists()
    assert all(path.exists() for path in (fx['bound'], fx['session_file'], fx['old_primary'], child, omp))


def test_clear_partial_failure_does_not_delete_latest_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / 'interrupted'
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    manager = HistoryManager(root, clock=_MutableClock())
    review = manager.preview('agent1', 0, mode='clear_all', keep_last=0)
    unlink = history_module.safe_unlink_verified

    def fail_middle(parent, path, version, digest):
        return (False, 'delete_failed') if path == fx['old_secondary'] else unlink(parent, path, version, digest)

    monkeypatch.setattr(history_module, 'safe_unlink_verified', fail_middle)
    ids = [item['id'] for item in reversed(review['candidates'])]
    result = manager.cleanup(review['preview_id'], ids, confirm_clear_all=True)
    assert [item['outcome'] for item in result['audit']] == ['deleted', 'failed', 'unprocessed']
    assert fx['recent'].exists() and fx['old_secondary'].exists() and not fx['old_primary'].exists()


def test_age_and_count_have_distinct_effects_and_do_not_allow_zero(tmp_path: Path) -> None:
    root = tmp_path / 'age-count'
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    _write_codex_transcript(fx['sessions_root'] / 'rollout-border.jsonl', session_id='border', cwd=root, age_days=14)
    manager = HistoryManager(root, clock=_MutableClock())
    for mode, days in [('age', 14), ('count', 0)]:
        with pytest.raises(ValueError, match='invalid_keep_last'):
            manager.preview('agent1', days, mode=mode, keep_last=0)
    assert manager.preview('agent1', 14, mode='age')['retained_count'] == 3
    assert manager.preview('agent1', 0, mode='count')['retained_count'] == 2
    assert manager.preview('agent1', 14, mode='age', keep_last=3)['retained_count'] == 4


def test_single_old_bound_conversation_survives_all_modes(tmp_path: Path) -> None:
    root = tmp_path / 'only'
    fx = build_trusted_codex_history_fixture(root)
    fx['old_primary'].unlink()
    fx['recent'].unlink()
    manager = HistoryManager(root, clock=_MutableClock())
    for mode, days, keep in [('age', 7, 1), ('count', 0, 1), ('clear_all', 0, 0)]:
        review = manager.preview('agent1', days, mode=mode, keep_last=keep)
        assert review['candidates'] == [] and review['retained_count'] == 1
    assert fx['bound'].exists()


def test_clear_rejects_changed_scope_and_expiry_without_deleting(tmp_path: Path) -> None:
    root = tmp_path / 'stale-clear'
    fx = build_trusted_codex_history_fixture(root)
    clock = _MutableClock()
    manager = HistoryManager(root, clock=clock)
    review = manager.preview('agent1', 0, mode='clear_all', keep_last=0)
    added = _write_codex_transcript(fx['sessions_root'] / 'rollout-added.jsonl', session_id='added', cwd=root, age_days=1)
    with pytest.raises(RuntimeError, match='preview_preflight_changed'):
        manager.cleanup(review['preview_id'], [item['id'] for item in review['candidates']], confirm_clear_all=True)
    review = manager.preview('agent1', 0, mode='clear_all', keep_last=0)
    clock.advance(seconds=121)
    with pytest.raises(RuntimeError, match='preview_expired'):
        manager.cleanup(review['preview_id'], [item['id'] for item in review['candidates']], confirm_clear_all=True)
    assert all(path.exists() for path in (added, fx['recent'], fx['old_primary'], fx['bound']))


def test_legacy_touch_does_not_evict_latest_timestamped_message(tmp_path: Path) -> None:
    root = tmp_path / 'mixed'
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    event = {'type': 'event_msg', 'timestamp': (NOW - timedelta(days=60)).isoformat(),
             'payload': {'type': 'agent_message', 'message': 'reply'}}
    _write_codex_transcript(fx['old_secondary'], session_id='sid-old-secondary', cwd=root, age_days=60,
                            body_lines=(json.dumps(event),))
    manager = HistoryManager(root, clock=_MutableClock())
    review = manager.preview('agent1', 0, mode='count')
    manager.cleanup(review['preview_id'], [item['id'] for item in review['candidates']])
    assert fx['old_secondary'].exists() and fx['recent'].exists() and not fx['old_primary'].exists()


def test_retained_residency_guard_blocks_history_cleanup_without_hibernation_record(tmp_path: Path) -> None:
    """A worker's guard outlives the daemon's hibernation.json; it is the only record of its session."""
    from cli.services.agent_history_guards import inspect_agent_runtime
    from cli.services.history_retention import HistoryPolicy

    root = tmp_path / 'worker-guard'
    fx = build_trusted_codex_history_fixture(root, with_second_old=True)
    layout: PathLayout = fx['layout']
    runtime_root = layout.runtime_state_root
    guard = layout.agent_provider_state_dir('agent1', 'codex') / 'residency-guard.json'
    retained = {
        'version': 1,
        'actor': 'agent1',
        'project_id': fx['identity'].project_id,
        'signature': 's' * 64,
        'phase': 'hibernated',
        'session_id': 'sid-old-primary',
        'checkpoint': {'session_id': 'sid-old-primary', 'revision': 'r1'},
        'acked': [],
    }
    assert not (layout.agent_dir('agent1') / 'hibernation.json').exists()
    manager = HistoryManager(root, clock=_MutableClock(NOW))
    # Without the guard the session it binds is an ordinary cleanup candidate.
    assert len(manager.preview('agent1', 30)['candidates']) == 2

    # 1. The sidecar does not name the guard's session; the guard alone must protect it.
    _write_json(guard, retained)
    info = inspect_agent_runtime(runtime_root, 'agent1')
    assert (info.hibernated, info.block_reason) == (True, 'hibernation_reference_active')
    scan = manager.scan()
    assert scan['coverage'] == 'complete' and scan['errors_by_reason'] == {}
    assert [(row['agent'], row['provider_blocks']) for row in scan['agents']] == [
        ('agent1', {'codex': 'hibernation_reference_active'}),
    ]
    for window in scan['agents'][0]['windows'].values():
        assert window['blocked_reason'] == 'hibernation_reference_active'
        assert window['candidate_count'] == 0
    for review in (
        lambda: manager.preview('agent1', 30),
        lambda: manager.preview('agent1', 0, mode='clear_all', keep_last=0),
        lambda: manager.tree_preview('agent1', HistoryPolicy('age', 30, 1, 'all')),
    ):
        with pytest.raises(RuntimeError, match='hibernation_reference_active'):
            review()
    assert all(path.exists() for path in (fx['old_primary'], fx['old_secondary'], fx['bound'], fx['recent']))

    # 2. Only a guard that provably binds nothing leaves the retained thresholds unchanged.
    _write_json(guard, {**retained, 'phase': 'opening', 'session_id': None, 'checkpoint': None})
    assert inspect_agent_runtime(runtime_root, 'agent1').block_reason is None
    preview = manager.preview('agent1', 30)
    assert len(preview['candidates']) == 2
    manager.cleanup(preview['preview_id'], [item['id'] for item in preview['candidates']])
    assert not fx['old_primary'].exists() and not fx['old_secondary'].exists()
    assert fx['bound'].exists() and fx['recent'].exists()
    # Cleanup never removes the guard itself to make its own way.
    assert json.loads(guard.read_text(encoding='utf-8'))['session_id'] is None

    # 3. A guard that cannot be read may bind any session.
    for content in ('{not json', '[]'):
        guard.write_text(content, encoding='utf-8')
        with pytest.raises(RuntimeError, match='agent_state_corrupt'):
            manager.preview('agent1', 30)
    guard.unlink()
    os.symlink(tmp_path / 'outside-guard.json', guard)
    with pytest.raises(RuntimeError, match='symlink_detected'):
        manager.preview('agent1', 30)
    assert fx['bound'].exists() and fx['recent'].exists()

    # 4. Like a hibernation record, a retained guard on a peer keeps the project from being idle.
    peer_root = tmp_path / 'peer-guard'
    build_trusted_codex_history_fixture(peer_root, agent='worker')
    peer_fx = build_trusted_codex_history_fixture(peer_root, agent='plain')
    _write_json(
        peer_fx['layout'].agent_provider_state_dir('worker', 'codex') / 'residency-guard.json',
        {**retained, 'actor': 'worker', 'project_id': peer_fx['identity'].project_id},
    )
    rows = {row['agent']: row for row in HistoryManager(peer_root, clock=_MutableClock(NOW)).scan()['agents']}
    assert rows['worker']['windows']['30']['blocked_reason'] == 'hibernation_reference_active'
    assert rows['plain']['windows']['30']['blocked_reason'] is None
    with pytest.raises(RuntimeError, match='hibernation_reference_active'):
        HistoryManager(peer_root, clock=_MutableClock(NOW)).preview('plain', 30)
    assert peer_fx['old_primary'].exists()
