from __future__ import annotations

from pathlib import Path
import io
import json
import shutil
import subprocess
from types import SimpleNamespace

from agents.config_loader import load_project_config
from agents.models import AgentRuntime, AgentState, AgentSpec, PermissionMode, QueuePolicy, RestoreMode, RuntimeMode, WorkspaceMode
from agents.store import AgentRuntimeStore
from ccbd import worker_lifecycle
from ccbd.keeper import ShutdownIntentStore
from ccbd.lifecycle_report_store import CcbdShutdownReportStore
from ccbd.models import LeaseHealth
from ccbd.services.lifecycle import CcbdLifecycleStore, build_lifecycle
from ccbd.services.start_policy import CcbdStartPolicy, CcbdStartPolicyStore
from ccbd.socket_client import CcbdClientError
from cli.context import CliContextBuilder
from cli.phase2_runtime.handlers_ops import handle_kill
from cli.render import render_kill
from cli.services.kill_runtime.agent_cleanup import collect_candidate_tmux_sockets, prepare_local_shutdown
from cli.services.kill_runtime.remote import await_remote_shutdown
from cli.services.kill_runtime.worker_gate import unsettled_workers
from cli.services.daemon_runtime.keeper import record_shutdown_intent
import cli.services.daemon as daemon_service
import cli.services.kill as kill_service
from cli.services.daemon import CcbdServiceError
from cli.models import ParsedKillCommand
from cli.services.daemon import KillSummary, shutdown_daemon
from cli.services.kill import kill_project
from provider_core.pathing import session_filename_for_agent
from cli.services.tmux_project_cleanup import ProjectTmuxCleanupSummary
from project.resolver import bootstrap_project
from workspace.materializer import WorkspaceMaterializer
from workspace.planner import WorkspacePlanner


def test_post_kill_cleanup_removes_retired_project_provider_cache(monkeypatch) -> None:
    context = SimpleNamespace(paths=SimpleNamespace())
    summary = KillSummary(
        project_id='project-id',
        state='unmounted',
        socket_path='/tmp/ccb.sock',
        forced=False,
        runtime_actions=('existing-action',),
    )
    monkeypatch.setattr(
        kill_service,
        'current_project_legacy_provider_cache_present',
        lambda _paths: True,
    )
    monkeypatch.setattr(
        kill_service,
        'cleanup_current_project_legacy_provider_caches',
        lambda _context, *, measure_bytes: SimpleNamespace(
            actions=(
                SimpleNamespace(kind='legacy_cache_link'),
                SimpleNamespace(kind='legacy_project_cache'),
            ),
            skipped_count=0,
        ),
    )

    result = kill_service._cleanup_legacy_provider_cache_after_kill(context, summary)

    assert result.runtime_actions == (
        'existing-action',
        'cleanup_legacy_provider_cache:deleted=1',
    )


def test_post_kill_cleanup_failure_is_deferred_non_destructively(monkeypatch) -> None:
    context = SimpleNamespace(paths=SimpleNamespace())
    summary = KillSummary(
        project_id='project-id',
        state='unmounted',
        socket_path='/tmp/ccb.sock',
        forced=False,
    )
    monkeypatch.setattr(
        kill_service,
        'current_project_legacy_provider_cache_present',
        lambda _paths: True,
    )
    monkeypatch.setattr(
        kill_service,
        'cleanup_current_project_legacy_provider_caches',
        lambda _context, *, measure_bytes: (_ for _ in ()).throw(RuntimeError('still busy')),
    )

    result = kill_service._cleanup_legacy_provider_cache_after_kill(context, summary)

    assert result.state == 'unmounted'
    assert 'cleanup deferred after kill' in result.runtime_warnings[0]


def test_post_kill_cleanup_does_not_run_when_shutdown_is_incomplete(monkeypatch) -> None:
    context = SimpleNamespace(paths=SimpleNamespace())
    summary = KillSummary(
        project_id='project-id',
        state='mounted',
        socket_path='/tmp/ccb.sock',
        forced=False,
    )
    monkeypatch.setattr(
        kill_service,
        'current_project_legacy_provider_cache_present',
        lambda _paths: (_ for _ in ()).throw(AssertionError('must not inspect cache')),
    )

    assert kill_service._cleanup_legacy_provider_cache_after_kill(context, summary) is summary


def _namespace_controller(*, destroyed: bool):
    return lambda paths, project_id: SimpleNamespace(
        destroy=lambda **kwargs: SimpleNamespace(
            destroyed=destroyed,
            namespace_epoch=1,
            tmux_socket_path=str(getattr(paths, 'ccbd_tmux_socket_path', '')),
            tmux_session_name='ccb-test',
            reason=str(kwargs.get('reason') or 'kill'),
        )
    )


def _git_worktree_spec() -> AgentSpec:
    return AgentSpec(
        name='agent1',
        provider='codex',
        target='.',
        workspace_mode=WorkspaceMode.GIT_WORKTREE,
        workspace_root=None,
        runtime_mode=RuntimeMode.PANE_BACKED,
        restore_default=RestoreMode.AUTO,
        permission_default=PermissionMode.MANUAL,
        queue_policy=QueuePolicy.SERIAL_PER_AGENT,
        branch_template=None,
    )


def test_await_remote_shutdown_waits_for_ccbd_and_keeper_exit(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-remote-waits-pids'
    project_root.mkdir(parents=True, exist_ok=True)
    bootstrap_project(project_root)
    context = CliContextBuilder().build(
        ParsedKillCommand(project=None, force=False),
        cwd=project_root,
        bootstrap_if_missing=False,
    )
    lease = SimpleNamespace(
        mount_state=SimpleNamespace(value='unmounted'),
        ccbd_pid=321,
        keeper_pid=654,
    )
    inspections: list[object] = []

    def _inspect(_context):
        inspections.append(object())
        return (
            None,
            None,
            SimpleNamespace(
                socket_connectable=False,
                health=LeaseHealth.UNMOUNTED,
                lease=lease,
            ),
        )

    alive = {321, 654}
    terminated: list[int] = []

    def _terminate(pid, *, timeout_s, is_pid_alive_fn):
        del timeout_s
        del is_pid_alive_fn
        terminated.append(pid)
        alive.discard(pid)
        return True

    summary = await_remote_shutdown(
        context,
        force=False,
        inspect_daemon_fn=_inspect,
        lease_health_cls=LeaseHealth,
        kill_summary_cls=KillSummary,
        timeout_s=0.01,
        lease_pid_fn=lambda lease: lease.ccbd_pid,
        keeper_pid_fn=lambda context, lease: lease.keeper_pid,
        wait_for_pid_exit_fn=lambda pid, timeout_s: False,
        wait_for_keeper_exit_fn=lambda context, timeout_s: False,
        is_pid_alive_fn=lambda pid: pid in alive,
        terminate_pid_tree_fn=_terminate,
        shutdown_timeout_s=0.01,
    )

    assert summary.state == 'unmounted'
    assert len(inspections) >= 2
    assert terminated == [321, 654]


def test_await_remote_shutdown_tracks_prepared_and_current_lease_pids(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-remote-prepared-and-current-pids'
    project_root.mkdir(parents=True, exist_ok=True)
    bootstrap_project(project_root)
    context = CliContextBuilder().build(
        ParsedKillCommand(project=None, force=False),
        cwd=project_root,
        bootstrap_if_missing=False,
    )
    new_lease = SimpleNamespace(
        mount_state=SimpleNamespace(value='unmounted'),
        ccbd_pid=9001,
        keeper_pid=9002,
    )
    alive = {111, 222, 9001, 9002}
    terminated: list[int] = []

    def _terminate(pid, *, timeout_s, is_pid_alive_fn):
        del timeout_s
        del is_pid_alive_fn
        terminated.append(pid)
        alive.discard(pid)
        return True

    await_remote_shutdown(
        context,
        force=False,
        inspect_daemon_fn=lambda _context: (
            None,
            None,
            SimpleNamespace(
                socket_connectable=False,
                health=LeaseHealth.UNMOUNTED,
                lease=new_lease,
            ),
        ),
        lease_health_cls=LeaseHealth,
        kill_summary_cls=KillSummary,
        timeout_s=0.01,
        expected_pids=(111, 222),
        lease_pid_fn=lambda lease: lease.ccbd_pid,
        keeper_pid_fn=lambda context, lease: lease.keeper_pid,
        wait_for_pid_exit_fn=lambda pid, timeout_s: False,
        wait_for_keeper_exit_fn=lambda context, timeout_s: False,
        is_pid_alive_fn=lambda pid: pid in alive,
        terminate_pid_tree_fn=_terminate,
        shutdown_timeout_s=0.01,
    )

    assert terminated == [111, 222, 9001, 9002]
    assert alive == set()


def test_await_remote_shutdown_finalizes_lifecycle_after_remote_stop(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-remote-finalizes-lifecycle'
    project_root.mkdir(parents=True, exist_ok=True)
    bootstrap_project(project_root)
    context = CliContextBuilder().build(
        ParsedKillCommand(project=None, force=False),
        cwd=project_root,
        bootstrap_if_missing=False,
    )
    finalized: list[Path] = []

    summary = await_remote_shutdown(
        context,
        force=False,
        inspect_daemon_fn=lambda _context: (
            None,
            None,
            SimpleNamespace(
                socket_connectable=False,
                health=LeaseHealth.UNMOUNTED,
                lease=SimpleNamespace(mount_state=SimpleNamespace(value='unmounted')),
            ),
        ),
        lease_health_cls=LeaseHealth,
        kill_summary_cls=KillSummary,
        timeout_s=0.01,
        is_pid_alive_fn=lambda pid: False,
        terminate_pid_tree_fn=lambda pid, timeout_s, is_pid_alive_fn: True,
        finalize_shutdown_lifecycle_fn=lambda current: finalized.append(current.project.project_root),
        shutdown_timeout_s=0.01,
    )

    assert summary.state == 'unmounted'
    assert finalized == [project_root]


def test_kill_project_returns_tmux_cleanup_summary(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-cleanup'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=True)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)

    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=False))
    monkeypatch.setattr(
        'cli.services.kill.cleanup_project_tmux_orphans_by_socket',
        lambda **kwargs: (
            ProjectTmuxCleanupSummary(
                socket_name=None,
                owned_panes=('%1',),
                active_panes=(),
                orphaned_panes=('%1',),
                killed_panes=('%1',),
            ),
        ),
    )
    monkeypatch.setattr(
        'cli.services.kill.TmuxCleanupHistoryStore',
        lambda paths: type('Store', (), {'append': staticmethod(lambda event: None)})(),
    )

    summary = kill_project(context, command)

    assert len(summary.cleanup_summaries) == 1
    assert summary.cleanup_summaries[0].killed_panes == ('%1',)


def test_kill_project_snapshots_control_plane_pids_before_remote_stop(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-pid-snapshot-before-remote'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    events: list[str] = []
    captured_expected_pids: list[tuple[int, ...]] = []

    class _FakeClient:
        def stop_all(self, *, force: bool):
            assert force is False
            events.append('remote_stop')
            return {
                'project_id': context.project.project_id,
                'state': 'unmounted',
                'socket_path': str(context.paths.ccbd_socket_path),
                'forced': False,
                'cleanup_summaries': [],
            }

    def _collect_authority(_project_root):
        events.append('collect_authority')
        return {111: [project_root / '.ccb' / 'ccbd' / 'lease.json']}

    monkeypatch.setattr(
        'cli.services.kill.connect_mounted_daemon',
        lambda context, allow_restart_stale: SimpleNamespace(client=_FakeClient()),
    )
    monkeypatch.setattr('cli.services.kill._collect_project_authority_pid_candidates', _collect_authority)
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=True))
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())
    monkeypatch.setattr(
        'cli.services.kill._await_remote_shutdown',
        lambda context, *, force, expected_pids: captured_expected_pids.append(tuple(expected_pids))
        or KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr('cli.services.kill._pid_matches_project', lambda pid, project_root, hint_paths: True)
    monkeypatch.setattr('cli.services.kill.is_pid_alive', lambda pid: pid == 111)
    monkeypatch.setattr('cli.services.kill.terminate_pid_tree', lambda pid, timeout_s, is_pid_alive_fn: True)

    kill_project(context, command)

    assert events == ['collect_authority', 'remote_stop']
    assert captured_expected_pids == [(111,)]


def _intent_project(tmp_path: Path, name: str):
    project_root = tmp_path / name
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    return CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False), command


def _patch_local_teardown(monkeypatch, events: list[str]) -> None:
    monkeypatch.setattr('cli.services.kill._collect_project_authority_pid_candidates', lambda _project_root: {})
    monkeypatch.setattr(
        'cli.services.kill._await_remote_shutdown',
        lambda context, *, force, expected_pids: KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=True))
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())
    monkeypatch.setattr(
        'cli.services.kill.record_shutdown_intent',
        lambda context, reason, **options: events.append(f"intent:{reason}:{options.get('stop_intent')}"),
    )


def test_graceful_remote_stop_records_shutdown_intent_only_after_the_daemon_accepted(tmp_path: Path, monkeypatch) -> None:
    context, command = _intent_project(tmp_path, 'repo-kill-intent-after-stop-all')
    events: list[str] = []

    class _FakeClient:
        def stop_all(self, *, force: bool):
            assert force is False
            events.append('remote_stop')
            return {
                'project_id': context.project.project_id,
                'state': 'unmounted',
                'socket_path': str(context.paths.ccbd_socket_path),
                'forced': False,
                'cleanup_summaries': [],
            }

    def _connect(_context, *, allow_restart_stale: bool):
        assert allow_restart_stale is False
        events.append('connect')
        return SimpleNamespace(client=_FakeClient())

    monkeypatch.setattr('cli.services.kill.connect_mounted_daemon', _connect)
    _patch_local_teardown(monkeypatch, events)

    summary = kill_project(context, command)

    assert events == ['connect', 'remote_stop', 'intent:kill:stop_all']
    assert summary.state == 'unmounted'


def test_forced_remote_stop_records_shutdown_intent_before_stop_all(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-forced-intent-before-stop-all'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=True)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    events: list[str] = []

    class _FakeClient:
        def stop_all(self, *, force: bool):
            assert force is True
            events.append('remote_stop')
            return {
                'project_id': context.project.project_id,
                'state': 'unmounted',
                'socket_path': str(context.paths.ccbd_socket_path),
                'forced': True,
                'cleanup_summaries': [],
            }

    monkeypatch.setattr(
        'cli.services.kill.connect_mounted_daemon',
        lambda context, allow_restart_stale: events.append('connect') or SimpleNamespace(client=_FakeClient()),
    )
    _patch_local_teardown(monkeypatch, events)

    summary = kill_project(context, command)

    assert events == ['connect', 'intent:kill:None', 'remote_stop']
    assert summary.state == 'unmounted' and summary.forced is True


def test_remote_stop_transport_loss_before_any_intent_falls_back_to_local_shutdown(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project_root = tmp_path / 'repo-kill-remote-stop-socket-race'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    events: list[str] = []

    class _DisappearingClient:
        def stop_all(self, *, force: bool):
            assert force is False
            events.append('remote_stop')
            cause = FileNotFoundError(2, 'No such file or directory')
            raise CcbdClientError(str(cause)) from cause

    monkeypatch.setattr(
        'cli.services.kill.connect_mounted_daemon',
        lambda context, allow_restart_stale: events.append('connect')
        or SimpleNamespace(client=_DisappearingClient()),
    )
    monkeypatch.setattr(
        'cli.services.kill.record_shutdown_intent',
        lambda context, reason: events.append(f'intent:{reason}'),
    )
    monkeypatch.setattr('cli.services.kill._collect_project_authority_pid_candidates', lambda _project_root: {})
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=True))
    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: events.append('local_shutdown')
        or KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())

    summary = kill_project(context, command)

    assert summary.state == 'unmounted'
    assert events == ['connect', 'remote_stop', 'local_shutdown']


def test_kill_project_writes_shutdown_report_after_remote_stop_all(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-report-remote'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    AgentRuntimeStore(context.paths).save(
        AgentRuntime(
            agent_name='demo',
            state=AgentState.STOPPED,
            pid=None,
            started_at='2026-04-03T00:00:00Z',
            last_seen_at='2026-04-03T00:00:01Z',
            runtime_ref=None,
            session_ref=None,
            workspace_path=str(context.paths.workspace_path('demo')),
            project_id=context.project.project_id,
            backend_type='tmux',
            queue_depth=0,
            socket_path=None,
            health='stopped',
            desired_state='stopped',
            reconcile_state='stopped',
        )
    )

    class _FakeClient:
        def stop_all(self, *, force: bool):
            assert force is False
            return {
                'project_id': context.project.project_id,
                'state': 'unmounted',
                'socket_path': str(context.paths.ccbd_socket_path),
                'forced': False,
                'stopped_agents': ['demo'],
                'cleanup_summaries': [],
            }

    monkeypatch.setattr(
        'cli.services.kill.connect_mounted_daemon',
        lambda context, allow_restart_stale: SimpleNamespace(client=_FakeClient()),
    )
    monkeypatch.setattr(
        'cli.services.kill.inspect_daemon',
        lambda context: (
            None,
            None,
            SimpleNamespace(
                socket_connectable=False,
                health=LeaseHealth.UNMOUNTED,
                lease=SimpleNamespace(mount_state=SimpleNamespace(value='unmounted')),
            ),
        ),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=True))
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())

    summary = kill_project(context, command)
    report = CcbdShutdownReportStore(context.paths).load()

    assert summary.state == 'unmounted'
    assert report is not None
    assert report.trigger == 'kill'
    assert report.reason == 'kill'
    assert report.status == 'ok'
    assert report.stopped_agents == ('demo',)


def test_kill_project_clears_start_policy(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-policy'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    CcbdStartPolicyStore(context.paths).save(
        CcbdStartPolicy(
            project_id=context.project.project_id,
            auto_permission=True,
            recovery_restore=True,
            last_started_at='2026-04-03T00:00:00Z',
            source='start_command',
        )
    )

    monkeypatch.setattr(
        'cli.services.kill.connect_mounted_daemon',
        lambda context, allow_restart_stale: SimpleNamespace(client=None),
    )
    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=True))
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())

    kill_project(context, command)

    assert CcbdStartPolicyStore(context.paths).load() is None


def test_kill_project_remote_stop_all_still_runs_local_cleanup(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-remote-hard-cleanup'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    seen: dict[str, object] = {}

    class _FakeClient:
        def stop_all(self, *, force: bool):
            assert force is False
            seen['remote_stop_all'] = True
            return {
                'project_id': context.project.project_id,
                'state': 'unmounted',
                'socket_path': str(context.paths.ccbd_socket_path),
                'forced': False,
                'cleanup_summaries': [],
            }

    monkeypatch.setattr(
        'cli.services.kill.connect_mounted_daemon',
        lambda context, allow_restart_stale: SimpleNamespace(client=_FakeClient()),
    )

    monkeypatch.setattr(
        'cli.services.kill.inspect_daemon',
        lambda context: (
            None,
            None,
            SimpleNamespace(
                socket_connectable=False,
                health=LeaseHealth.UNMOUNTED,
                lease=SimpleNamespace(mount_state=SimpleNamespace(value='unmounted')),
            ),
        ),
    )
    monkeypatch.delenv('TMUX', raising=False)
    monkeypatch.delenv('CCB_TMUX_SOCKET', raising=False)
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=True))

    def _cleanup(**kwargs):
        seen['cleanup'] = kwargs['active_panes_by_socket']
        return ()

    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', _cleanup)

    summary = kill_project(context, command)

    assert seen['remote_stop_all'] is True
    assert 'shutdown_daemon' not in seen
    assert seen['cleanup'] == {None: ()}
    assert summary.state == 'unmounted'


def test_kill_project_uses_current_tmux_socket_when_binding_missing(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-current-socket'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=True)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    seen: dict[str, object] = {}

    monkeypatch.setenv('TMUX', '/tmp/tmux-1000/ccb,123,0')
    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=False))

    def _cleanup(**kwargs):
        seen['active_panes_by_socket'] = kwargs['active_panes_by_socket']
        return ()

    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', _cleanup)
    monkeypatch.setattr(
        'cli.services.kill.TmuxCleanupHistoryStore',
        lambda paths: type('Store', (), {'append': staticmethod(lambda event: None)})(),
    )

    kill_project(context, command)

    assert seen['active_panes_by_socket'] == {'/tmp/tmux-1000/ccb': ()}


def test_collect_candidate_tmux_sockets_preserves_tmux_socket_path(monkeypatch) -> None:
    monkeypatch.delenv('CCB_TMUX_SOCKET', raising=False)
    monkeypatch.delenv('CCB_TMUX_SOCKET_PATH', raising=False)
    monkeypatch.setenv('TMUX', '/tmp/ccb project/tmux.sock,123,0')

    assert collect_candidate_tmux_sockets() == {'/tmp/ccb project/tmux.sock'}


def test_prepare_local_shutdown_captures_runtime_tmux_socket_path(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-runtime-socket-path'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    context = CliContextBuilder().build(
        ParsedKillCommand(project=None, force=False),
        cwd=project_root,
        bootstrap_if_missing=False,
    )
    AgentRuntimeStore(context.paths).save(
        AgentRuntime(
            agent_name='demo',
            state=AgentState.IDLE,
            pid=None,
            started_at='2026-04-01T00:00:00Z',
            last_seen_at='2026-04-01T00:00:00Z',
            runtime_ref='tmux:%1',
            session_ref=None,
            workspace_path=str(context.paths.workspace_path('demo')),
            project_id=context.project.project_id,
            backend_type='pane-backed',
            queue_depth=0,
            socket_path=str(context.paths.ccbd_socket_path),
            health='healthy',
            tmux_socket_path='/tmp/ccb project/tmux.sock',
        )
    )
    monkeypatch.delenv('TMUX', raising=False)
    monkeypatch.delenv('CCB_TMUX_SOCKET', raising=False)
    monkeypatch.delenv('CCB_TMUX_SOCKET_PATH', raising=False)

    preparation = prepare_local_shutdown(
        context,
        force=False,
        collect_agent_pid_candidates_fn=lambda **kwargs: {},
        collect_project_authority_pid_candidates_fn=lambda _project_root: {},
    )

    assert '/tmp/ccb project/tmux.sock' in preparation.tmux_sockets


def test_kill_project_terminates_runtime_pid_files(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-pids'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)

    runtime_dir = context.paths.agent_provider_runtime_dir('demo', 'codex')
    runtime_dir.mkdir(parents=True, exist_ok=True)
    helper_path = context.paths.agent_helper_path('demo')
    helper_path.write_text(
        (
            '{"schema_version":1,"record_type":"provider_helper_manifest","agent_name":"demo",'
            '"runtime_generation":2,"helper_kind":"codex_bridge","leader_pid":111,"pgid":111,'
            '"started_at":"2026-04-21T00:00:00Z","owner_daemon_generation":5,"state":"running"}\n'
        ),
        encoding='utf-8',
    )
    bridge_pid = runtime_dir / 'bridge.pid'
    codex_pid = runtime_dir / 'codex.pid'
    bridge_pid.write_text('111\n', encoding='utf-8')
    codex_pid.write_text('222\n', encoding='utf-8')
    AgentRuntimeStore(context.paths).save(
        AgentRuntime(
            agent_name='demo',
            state=AgentState.IDLE,
            pid=333,
            started_at='2026-04-01T00:00:00Z',
            last_seen_at='2026-04-01T00:00:00Z',
            runtime_ref='tmux:%1',
            session_ref=str(project_root / '.ccb' / '.codex-demo-session'),
            workspace_path=str(context.paths.workspace_path('demo')),
            project_id=context.project.project_id,
            backend_type='pane-backed',
            queue_depth=2,
            socket_path=str(context.paths.ccbd_socket_path),
            health='healthy',
        )
    )

    terminated: list[int] = []
    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=False))
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())
    monkeypatch.setattr(
        'cli.services.kill.TmuxCleanupHistoryStore',
        lambda paths: type('Store', (), {'append': staticmethod(lambda event: None)})(),
    )
    monkeypatch.setattr('cli.services.kill._pid_matches_project', lambda pid, project_root, hint_paths: True)
    monkeypatch.setattr('cli.services.kill.is_pid_alive', lambda pid: pid in {111, 222, 333})
    monkeypatch.setattr(
        'cli.services.kill.terminate_pid_tree',
        lambda pid, timeout_s, is_pid_alive_fn: terminated.append(pid) or True,
    )

    kill_project(context, command)

    assert terminated == [111, 222, 333]
    assert bridge_pid.exists() is False
    assert codex_pid.exists() is False
    assert helper_path.exists() is False
    runtime = AgentRuntimeStore(context.paths).load('demo')
    assert runtime is not None
    assert runtime.state is AgentState.STOPPED
    assert runtime.pid is None
    assert runtime.runtime_ref is None
    assert runtime.desired_state == 'stopped'
    assert runtime.reconcile_state == 'stopped'


def test_kill_project_graceful_refusal_runs_no_local_teardown(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-worker-not-settled'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)

    runtime_dir = context.paths.agent_provider_runtime_dir('demo', 'codex')
    runtime_dir.mkdir(parents=True, exist_ok=True)
    helper_path = context.paths.agent_helper_path('demo')
    helper_path.write_text('{}\n', encoding='utf-8')
    codex_pid = runtime_dir / 'codex.pid'
    codex_pid.write_text('222\n', encoding='utf-8')
    AgentRuntimeStore(context.paths).save(
        AgentRuntime(
            agent_name='demo',
            state=AgentState.IDLE,
            pid=333,
            started_at='2026-04-01T00:00:00Z',
            last_seen_at='2026-04-01T00:00:00Z',
            runtime_ref='tmux:%1',
            session_ref=str(project_root / '.ccb' / '.codex-demo-session'),
            workspace_path=str(context.paths.workspace_path('demo')),
            project_id=context.project.project_id,
            backend_type='pane-backed',
            queue_depth=0,
            socket_path=str(context.paths.ccbd_socket_path),
            health='healthy',
        )
    )
    events: list[str] = []

    class _RefusingClient:
        def stop_all(self, *, force: bool):
            assert force is False
            events.append('remote_stop')
            return {
                'project_id': context.project.project_id,
                'state': 'worker_not_settled',
                'socket_path': str(context.paths.ccbd_socket_path),
                'forced': False,
                'unsettled_workers': [{'agent_name': 'demo', 'reason': 'background_work'}],
                'cleanup_summaries': [],
            }

    monkeypatch.setattr(
        'cli.services.kill.connect_mounted_daemon',
        lambda context, allow_restart_stale: SimpleNamespace(client=_RefusingClient()),
    )
    monkeypatch.setattr(
        'cli.services.kill.record_shutdown_intent',
        lambda context, reason: events.append(f'intent:{reason}'),
    )
    monkeypatch.setattr('cli.services.kill._collect_project_authority_pid_candidates', lambda _project_root: {})
    monkeypatch.setattr(
        'cli.services.kill._await_remote_shutdown',
        lambda context, *, force, expected_pids: events.append('await_remote_shutdown'),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr(
        'cli.services.kill.ProjectNamespaceController',
        lambda paths, project_id: SimpleNamespace(destroy=lambda **kwargs: events.append('destroy_namespace')),
    )
    monkeypatch.setattr(
        'cli.services.kill.cleanup_project_tmux_orphans_by_socket',
        lambda **kwargs: events.append('cleanup_tmux_orphans') or (),
    )
    monkeypatch.setattr('cli.services.kill.is_pid_alive', lambda pid: pid in {222, 333})
    monkeypatch.setattr('cli.services.kill._pid_matches_project', lambda pid, project_root, hint_paths: True)
    monkeypatch.setattr(
        'cli.services.kill.terminate_pid_tree',
        lambda pid, timeout_s, is_pid_alive_fn: events.append(f'terminate_pid:{pid}') or True,
    )

    summary = kill_project(context, command)

    assert events == ['remote_stop']
    assert ShutdownIntentStore(context.paths).load() is None  # the daemon refused: nothing was published
    assert summary.state == 'worker_not_settled'
    assert summary.runtime_warnings == ('worker_not_settled:demo:background_work',)
    runtime = AgentRuntimeStore(context.paths).load('demo')
    assert runtime is not None and runtime.state is AgentState.IDLE
    assert runtime.pid == 333 and runtime.runtime_ref == 'tmux:%1'
    assert helper_path.exists() and codex_pid.exists()
    assert CcbdShutdownReportStore(context.paths).load() is None


def _lifecycle(context, *, desired_state: str, project_id: str | None = None, phase: str | None = None,
               shutdown_intent: str | None = None, generation: int = 1):
    lifecycle = build_lifecycle(
        project_id=project_id or context.project.project_id,
        occurred_at='2026-12-17T00:00:00Z',
        desired_state=desired_state,
        phase=phase or ('unmounted' if desired_state == 'stopped' else 'mounted'),
        generation=generation,
        shutdown_intent=shutdown_intent,
    )
    CcbdLifecycleStore(context.paths).save(lifecycle)
    return lifecycle


def test_shutdown_intent_is_written_only_for_the_stop_the_lifecycle_carries(tmp_path: Path) -> None:
    context, _command = _intent_project(tmp_path, 'repo-kill-intent-after-start')
    running = _lifecycle(context, desired_state='running')  # a start asked to run the project again after the stop

    assert record_shutdown_intent(context, reason='kill', stop_intent='stop_all', generation=1) is False

    assert ShutdownIntentStore(context.paths).load() is None
    assert CcbdLifecycleStore(context.paths).load() == running

    _lifecycle(context, desired_state='stopped', phase='stopping', shutdown_intent='stop_all')  # the daemon accepted
    assert record_shutdown_intent(context, reason='kill', stop_intent='stop_all', generation=1) is True
    intent = ShutdownIntentStore(context.paths).load()
    assert (intent.project_id, intent.reason) == (context.project.project_id, 'kill')
    assert CcbdLifecycleStore(context.paths).load().shutdown_intent == 'kill'

    ShutdownIntentStore(context.paths).clear()
    for lifecycle_kwargs in (
        dict(desired_state='stopped', phase='failed'),  # a startup failure stopped the project: no stop was accepted
        dict(desired_state='stopped', phase='stopping', shutdown_intent='stop_all', generation=2),  # a replacement mount
        dict(desired_state='stopped', phase='stopping', shutdown_intent='stop_all', project_id='another-project'),
        dict(desired_state='running', phase='stopping', shutdown_intent='stop_all'),  # a start came since
    ):
        _lifecycle(context, **lifecycle_kwargs)
        assert record_shutdown_intent(context, reason='kill', stop_intent='stop_all', generation=1) is False, lifecycle_kwargs
        assert ShutdownIntentStore(context.paths).load() is None, lifecycle_kwargs

    _lifecycle(context, desired_state='running')  # a forced stop, or a daemon that cannot be asked, owes no proof
    assert record_shutdown_intent(context, reason='kill') is True
    assert CcbdLifecycleStore(context.paths).load().desired_state == 'stopped'


def _lost_reply_project(tmp_path: Path, monkeypatch, name: str):
    context, command = _intent_project(tmp_path, name)
    events: list[str] = []

    class _LostReplyClient:
        def stop_all(self, *, force: bool):
            assert force is False
            events.append('remote_stop')
            raise CcbdClientError('timed out waiting for ccbd')

    monkeypatch.setattr(
        'cli.services.kill.connect_mounted_daemon',
        lambda context, allow_restart_stale: SimpleNamespace(
            client=_LostReplyClient(), inspection=SimpleNamespace(lease=SimpleNamespace(generation=1)),
        ),
    )
    monkeypatch.setattr('cli.services.kill._collect_project_authority_pid_candidates', lambda _project_root: {})
    monkeypatch.setattr(
        'cli.services.kill._unsettled_workers',
        lambda context: events.append('local_gate') or {'demo': 'runtime_unknown'},
    )
    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: events.append('shutdown_daemon')
        or KillSummary(project_id=context.project.project_id, state='unmounted',
                       socket_path=str(context.paths.ccbd_socket_path), forced=force),
    )
    monkeypatch.setattr(
        'cli.services.kill._await_remote_shutdown',
        lambda context, *, force, expected_pids: events.append('await_remote_shutdown')
        or KillSummary(project_id=context.project.project_id, state='unmounted',
                       socket_path=str(context.paths.ccbd_socket_path), forced=force),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=True))
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())
    return context, command, events


def test_a_lost_graceful_reply_proven_accepted_awaits_the_daemon_instead_of_tearing_down_locally(
    tmp_path: Path, monkeypatch,
) -> None:
    context, command, events = _lost_reply_project(tmp_path, monkeypatch, 'repo-kill-lost-reply-accepted')
    _lifecycle(context, desired_state='stopped', phase='stopping', shutdown_intent='stop_all')  # published when it accepted

    summary = kill_project(context, command)

    assert summary.state == 'unmounted' and not summary.refused
    assert events == ['remote_stop', 'await_remote_shutdown']  # no local gate, no local shutdown
    assert ShutdownIntentStore(context.paths).load().reason == 'kill'


def test_a_lost_graceful_reply_without_proof_of_acceptance_is_still_gated_locally(
    tmp_path: Path, monkeypatch,
) -> None:
    context, command, events = _lost_reply_project(tmp_path, monkeypatch, 'repo-kill-lost-reply-unproven')
    _lifecycle(context, desired_state='running')  # a new start, or a daemon still deciding: nothing proves a stop

    summary = kill_project(context, command)

    assert summary.refused and summary.runtime_warnings == ('worker_not_settled:demo:runtime_unknown',)
    assert events == ['remote_stop', 'local_gate']
    assert ShutdownIntentStore(context.paths).load() is None


def test_a_startup_failure_that_stopped_the_project_is_not_taken_for_a_lost_reply_s_acceptance(
    tmp_path: Path, monkeypatch,
) -> None:
    context, command, events = _lost_reply_project(tmp_path, monkeypatch, 'repo-kill-lost-reply-startup-failure')
    _lifecycle(context, desired_state='stopped', phase='failed')  # a keeper recovery failed after the connect
    destroyed: list[dict] = []
    monkeypatch.setattr(
        'cli.services.kill.ProjectNamespaceController',
        lambda paths, project_id: SimpleNamespace(destroy=lambda **kwargs: destroyed.append(kwargs)),
    )

    summary = kill_project(context, command)

    # No stop was accepted, so the busy worker is still the local gate's to protect.
    assert summary.refused and summary.runtime_warnings == ('worker_not_settled:demo:runtime_unknown',)
    assert events == ['remote_stop', 'local_gate'] and destroyed == []
    assert ShutdownIntentStore(context.paths).load() is None


def test_another_mount_s_stop_is_not_taken_for_a_lost_reply_s_acceptance(tmp_path: Path, monkeypatch) -> None:
    context, command, events = _lost_reply_project(tmp_path, monkeypatch, 'repo-kill-lost-reply-replaced')
    _lifecycle(context, desired_state='stopped', phase='stopping', shutdown_intent='stop_all', generation=2)  # mount 1 was connected

    summary = kill_project(context, command)

    assert summary.refused and events == ['remote_stop', 'local_gate']
    assert ShutdownIntentStore(context.paths).load() is None


def test_kill_project_completes_once_the_worker_that_refused_the_graceful_stop_settles(tmp_path: Path, monkeypatch) -> None:
    context, command = _intent_project(tmp_path, 'repo-kill-retry-after-refusal')
    answers = iter([
        dict(
            project_id=context.project.project_id,
            state='worker_not_settled',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=False,
            unsettled_workers=[{'agent_name': 'demo', 'reason': 'task_in_flight'}],
            cleanup_summaries=[],
        ),
        dict(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=False,
            cleanup_summaries=[],
        ),
    ])

    class _Daemon:
        def stop_all(self, *, force: bool):
            assert force is False
            return next(answers)

    monkeypatch.setattr(
        'cli.services.kill.connect_mounted_daemon',
        lambda context, allow_restart_stale: SimpleNamespace(client=_Daemon()),
    )
    monkeypatch.setattr('cli.services.kill._collect_project_authority_pid_candidates', lambda _project_root: {})
    monkeypatch.setattr(
        'cli.services.kill.inspect_daemon',
        lambda context: (
            None,
            None,
            SimpleNamespace(
                socket_connectable=False,
                health=LeaseHealth.UNMOUNTED,
                lease=SimpleNamespace(mount_state=SimpleNamespace(value='unmounted')),
            ),
        ),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=True))
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())

    refused = kill_project(context, command)

    assert refused.refused and refused.runtime_warnings == ('worker_not_settled:demo:task_in_flight',)
    assert ShutdownIntentStore(context.paths).load() is None  # the keeper never heard of a stop
    assert CcbdShutdownReportStore(context.paths).load() is None

    _lifecycle(context, desired_state='stopped', shutdown_intent='stop_all')  # what the daemon wrote when it accepted
    stopped = kill_project(context, command)  # the late job was answered and acknowledged since

    assert stopped.state == 'unmounted' and not stopped.refused
    assert ShutdownIntentStore(context.paths).load().reason == 'kill'
    assert CcbdShutdownReportStore(context.paths).load().trigger == 'kill'


def test_kill_project_without_daemon_refuses_an_unsettled_worker_before_any_teardown(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-daemonless-worker'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    events: list[str] = []

    monkeypatch.setattr(
        'cli.services.kill.connect_mounted_daemon',
        lambda context, allow_restart_stale: (_ for _ in ()).throw(CcbdServiceError('down')),
    )
    monkeypatch.setattr('cli.services.kill._collect_project_authority_pid_candidates', lambda _project_root: {})
    monkeypatch.setattr('cli.services.kill._unsettled_workers', lambda context: {'demo': 'lease_conflict'})
    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: events.append('shutdown_daemon')
        or KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr(
        'cli.services.kill.ProjectNamespaceController',
        lambda paths, project_id: SimpleNamespace(destroy=lambda **kwargs: events.append('destroy_namespace')),
    )
    monkeypatch.setattr(
        'cli.services.kill.cleanup_project_tmux_orphans_by_socket',
        lambda **kwargs: events.append('cleanup_tmux_orphans') or (),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)

    summary = kill_project(context, command)

    assert events == []
    assert summary.state == 'worker_not_settled' and summary.forced is False
    assert summary.runtime_warnings == ('worker_not_settled:demo:lease_conflict',)


def test_kill_project_force_tears_down_without_asking_the_worker_gate(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-force-worker'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=True)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    events: list[str] = []

    monkeypatch.setattr(
        'cli.services.kill.connect_mounted_daemon',
        lambda context, allow_restart_stale: (_ for _ in ()).throw(CcbdServiceError('down')),
    )
    monkeypatch.setattr('cli.services.kill._collect_project_authority_pid_candidates', lambda _project_root: {})
    monkeypatch.setattr(
        'cli.services.kill._unsettled_workers',
        lambda context: events.append('worker_gate') or {'demo': 'lease_conflict'},
    )
    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: events.append(f'shutdown_daemon:{force}')
        or KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr(
        'cli.services.kill.ProjectNamespaceController',
        lambda paths, project_id: SimpleNamespace(destroy=lambda **kwargs: events.append('destroy_namespace')),
    )
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)

    summary = kill_project(context, command)

    assert events == ['destroy_namespace', 'shutdown_daemon:True']
    assert summary.state == 'unmounted' and summary.forced is True


def test_remote_stop_malformed_answer_is_not_taken_for_a_completed_stop(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-malformed-answer'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    events: list[str] = []

    class _MalformedClient:
        def stop_all(self, *, force: bool):
            events.append('remote_stop')
            return {}

    monkeypatch.setattr(
        'cli.services.kill.connect_mounted_daemon',
        lambda context, allow_restart_stale: SimpleNamespace(client=_MalformedClient()),
    )
    monkeypatch.setattr(
        'cli.services.kill.record_shutdown_intent',
        lambda context, reason: events.append(f'intent:{reason}'),
    )
    monkeypatch.setattr('cli.services.kill._collect_project_authority_pid_candidates', lambda _project_root: {})
    monkeypatch.setattr(
        'cli.services.kill._unsettled_workers',
        lambda context: events.append('worker_gate') or {},
    )
    monkeypatch.setattr(
        'cli.services.kill._await_remote_shutdown',
        lambda context, *, force, expected_pids: events.append('await_remote_shutdown'),
    )
    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: events.append('shutdown_daemon')
        or KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=True))
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)

    summary = kill_project(context, command)

    assert events == ['remote_stop', 'worker_gate', 'shutdown_daemon']
    assert summary.state == 'unmounted'


def test_unsettled_workers_refuses_a_worker_pane_this_process_cannot_settle(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-worker-gate'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    # The gate reads exactly this: a parsed config naming the worker's agent, and its launch sidecar.
    assert tuple(load_project_config(context.project.project_root).config.agents) == ('demo',)
    sidecar = context.paths.ccb_dir / session_filename_for_agent('codex', 'demo')
    sidecar.write_text(
        json.dumps({'agent_name': 'demo', 'provider': 'codex', 'ccb_project_id': context.project.project_id, 'ccb_worker_signature': 'sig', 'pane_id': '%1', 'tmux_socket_path': '/tmp/ccb-worker.sock', 'ccb_session_id': 'launch-1'}),
        encoding='utf-8',
    )
    queried: list[list[str]] = []

    def _tmux(command, **kwargs):
        queried.append(list(command))
        return SimpleNamespace(returncode=0, stderr='', stdout='%1|0|demo|launch-1\n')

    # The policy hands this agent's pane to a worker; only tmux's pane query is answered here.
    monkeypatch.setattr(
        worker_lifecycle.managed,
        '_policy',
        lambda: SimpleNamespace(supported=lambda provider: True, mode=lambda spec: 'auto'),
    )
    monkeypatch.setattr(worker_lifecycle.subprocess, 'run', _tmux)

    assert unsettled_workers(context) == {'demo': 'runtime_unknown'}
    argv = queried[-1]
    assert argv[argv.index('-S') + 1] == '/tmp/ccb-worker.sock'
    assert argv[3:5] == ['list-panes', '-a']

    # Without the launch record nothing names a worker's pane, so there is nothing to refuse.
    sidecar.unlink()
    assert unsettled_workers(context) == {}


def test_unsettled_workers_refuses_a_removed_worker_while_its_pane_survives(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-removed-worker'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    # ``gone`` left the config, but its worker launch record still names a live pane.
    (context.paths.ccb_dir / session_filename_for_agent('codex', 'gone')).write_text(
        json.dumps(
            {
                'agent_name': 'gone',
                'provider': 'codex',
                'ccb_project_id': context.project.project_id,
                'ccb_worker_signature': 'sig',
                'pane_id': '%2',
                'tmux_socket_path': '/tmp/ccb-worker.sock',
                'ccb_session_id': 'launch-2',
            }
        ),
        encoding='utf-8',
    )
    answer = SimpleNamespace(returncode=0, stderr='', stdout='%2|0|gone|launch-2\n')
    monkeypatch.setattr(worker_lifecycle.subprocess, 'run', lambda command, **kwargs: answer)

    assert unsettled_workers(context) == {'gone': 'runtime_unknown'}

    answer.stdout = '%2|1|gone|launch-2\n'  # tmux lists the pane dead
    assert unsettled_workers(context) == {}


def test_unsettled_workers_fails_closed_on_an_unreadable_config_with_worker_evidence(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-kill-unreadable-config'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    (project_root / '.ccb' / 'ccb.config').write_text('[agents\n', encoding='utf-8')
    sidecar = context.paths.ccb_dir / session_filename_for_agent('codex', 'demo')
    sidecar.write_text(
        json.dumps(
            {
                'agent_name': 'demo',
                'provider': 'codex',
                'ccb_project_id': context.project.project_id,
                'ccb_worker_signature': 'sig',
                'pane_id': '%1',
                'ccb_session_id': 'launch-1',
            }
        ),
        encoding='utf-8',
    )

    assert unsettled_workers(context) == {'demo': 'config_invalid'}

    sidecar.unlink()
    assert unsettled_workers(context) == {}


def test_unsettled_workers_refuses_a_persisted_worker_binding_whose_sidecar_is_gone(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-sidecar-less-worker'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    # ``gone`` left the config and lost its sidecar; the daemon record of its binding still names the pane.
    hibernation = context.paths.agent_dir('gone') / 'hibernation.json'
    hibernation.parent.mkdir(parents=True, exist_ok=True)
    hibernation.write_text(
        json.dumps({'binding': {'pane': '%3', 'socket': '/tmp/ccb-worker.sock'}}),
        encoding='utf-8',
    )
    queried: list[list[str]] = []
    answer = SimpleNamespace(returncode=0, stderr='', stdout='%3|0|gone|launch-3\n')

    def _tmux(command, **kwargs):
        queried.append(list(command))
        return answer

    monkeypatch.setattr(worker_lifecycle.subprocess, 'run', _tmux)

    assert unsettled_workers(context) == {'gone': 'runtime_unknown'}  # tmux lists the pane live
    assert queried[-1][queried[-1].index('-S') + 1] == '/tmp/ccb-worker.sock'
    assert queried[-1][3:5] == ['list-panes', '-a']

    answer.stdout = 'not a pane listing\n'  # tmux answered something unexpected
    assert unsettled_workers(context) == {'gone': 'runtime_unknown'}
    answer.stdout = '%3|1|gone|launch-3\n'  # tmux lists the pane dead
    assert unsettled_workers(context) == {}


def _gate_project(tmp_path: Path, name: str, config: str):
    project_root = tmp_path / name
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text(config, encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    return CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)


def _gate_tmux(monkeypatch, pane: str, agent: str = 'gone') -> tuple[list[list[str]], SimpleNamespace]:
    queried: list[list[str]] = []
    answer = SimpleNamespace(returncode=0, stderr='', stdout=f'{pane}|0|{agent}|launch\n')
    monkeypatch.setattr(worker_lifecycle.subprocess, 'run', lambda command, **kwargs: queried.append(list(command)) or answer)
    return queried, answer


def test_unsettled_workers_refuses_a_removed_legacy_auto_omp_worker(tmp_path: Path, monkeypatch) -> None:
    context = _gate_project(tmp_path, 'repo-kill-legacy-omp-worker', 'demo:codex\n')
    # A legacy auto OMP worker is declared by its signature alone; its mode is not ``ondemand``.
    (context.paths.ccb_dir / session_filename_for_agent('omp', 'gone')).write_text(
        json.dumps(
            {
                'agent_name': 'gone',
                'provider': 'omp',
                'ccb_project_id': context.project.project_id,
                'omp_worker_signature': 'sig',
                'omp_worker_mode': 'auto',
                'pane_id': '%4',
                'tmux_socket_path': '/tmp/ccb-worker.sock',
                'ccb_session_id': 'launch',
            }
        ),
        encoding='utf-8',
    )
    queried, answer = _gate_tmux(monkeypatch, '%4')

    assert unsettled_workers(context) == {'gone': 'runtime_unknown'}
    assert queried[-1][queried[-1].index('-S') + 1] == '/tmp/ccb-worker.sock'

    answer.stdout = '%4|1|gone|launch\n'  # tmux lists the pane dead
    assert unsettled_workers(context) == {}


def test_unsettled_workers_refuses_a_guard_only_worker_no_record_names_a_provider_for(tmp_path: Path) -> None:
    context = _gate_project(tmp_path, 'repo-kill-guard-only-worker', 'demo:codex\n')
    # No sidecar and no runtime record: a guard kept under a provider nothing names is the only evidence.
    guard = context.paths.agent_provider_state_dir('gone', 'claude') / 'residency-guard.json'
    guard.parent.mkdir(parents=True, exist_ok=True)
    guard.write_text('{}', encoding='utf-8')

    assert unsettled_workers(context) == {'gone': 'runtime_unknown'}


def test_unsettled_workers_gates_the_pane_of_the_sidecars_provider_not_the_configs(tmp_path: Path, monkeypatch) -> None:
    context = _gate_project(tmp_path, 'repo-kill-sidecar-provider-wins', 'demo:claude\n')
    # The config moved ``demo`` to claude; the worker launch record still names its codex pane.
    (context.paths.ccb_dir / session_filename_for_agent('codex', 'demo')).write_text(
        json.dumps(
            {
                'agent_name': 'demo',
                'provider': 'codex',
                'ccb_project_id': context.project.project_id,
                'ccb_worker_signature': 'sig',
                'pane_id': '%5',
                'tmux_socket_path': '/tmp/ccb-worker.sock',
                'ccb_session_id': 'launch',
            }
        ),
        encoding='utf-8',
    )
    queried, _answer = _gate_tmux(monkeypatch, '%5', 'demo')

    assert unsettled_workers(context) == {'demo': 'runtime_unknown'}
    argv = queried[-1]
    assert argv[argv.index('-S') + 1] == '/tmp/ccb-worker.sock'
    assert argv[3:5] == ['list-panes', '-a']


def test_unsettled_workers_keeps_the_refusal_on_conflicting_pane_evidence(tmp_path: Path, monkeypatch) -> None:
    context = _gate_project(tmp_path, 'repo-kill-conflicting-pane-evidence', 'demo:codex\n')
    (context.paths.ccb_dir / session_filename_for_agent('codex', 'gone')).write_text(
        json.dumps(
            {
                'agent_name': 'gone',
                'provider': 'codex',
                'ccb_project_id': context.project.project_id,
                'ccb_worker_signature': 'sig',
                'pane_id': '%6',
                'tmux_socket_path': '/tmp/ccb-worker.sock',
                'ccb_session_id': 'launch',
            }
        ),
        encoding='utf-8',
    )
    hibernation = context.paths.agent_dir('gone') / 'hibernation.json'
    hibernation.parent.mkdir(parents=True, exist_ok=True)
    hibernation.write_text(
        json.dumps({'binding': {'pane': '%7', 'socket': '/tmp/ccb-worker.sock'}}),
        encoding='utf-8',
    )
    _queried, answer = _gate_tmux(monkeypatch, '%6')
    answer.stdout = '%6|1|gone|launch\n'  # the sidecar's pane is listed dead
    monkeypatch.setattr(worker_lifecycle, '_pane_gone', lambda socket, pane: True, raising=False)

    # Both panes read as gone, yet the records disagree about which pane was the worker.
    assert unsettled_workers(context) == {'gone': 'runtime_unknown'}


def test_handle_kill_exits_nonzero_only_when_the_stop_was_refused() -> None:
    def _run(state: str) -> tuple[int, str]:
        summary = KillSummary(project_id='proj-1', state=state, socket_path='/tmp/ccb.sock', forced=False)
        out = io.StringIO()
        services = SimpleNamespace(
            kill_project=lambda context, command: summary,
            write_lines=lambda out, lines: out.write('\n'.join(lines) + '\n'),
            render_kill=render_kill,
        )
        code = handle_kill(SimpleNamespace(), SimpleNamespace(), out, services)
        return code, out.getvalue()

    code, text = _run('unmounted')
    assert code == 0 and 'kill_status: ok' in text
    code, text = _run('worker_not_settled')
    assert code == 1
    assert 'kill_status: refused' in text and 'state: worker_not_settled' in text


def test_kill_project_force_terminates_authority_pids_via_project_cmdline_without_procfs(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-authority-pids-cmdline'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=True)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)

    terminated: list[int] = []
    monkeypatch.setattr('cli.services.kill.connect_mounted_daemon', lambda context, allow_restart_stale: (_ for _ in ()).throw(CcbdServiceError('down')))
    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr(
        'cli.services.kill._collect_project_authority_pid_candidates',
        lambda _project_root: {
            321: [context.paths.ccbd_lease_path],
            654: [context.paths.ccbd_keeper_path],
        },
    )
    monkeypatch.setattr('cli.services.kill._read_proc_path', lambda pid, entry: None)
    monkeypatch.setattr(
        'cli.services.kill._read_proc_cmdline',
        lambda pid: (
            f'/usr/bin/python /opt/ccb/lib/ccbd/main.py --project {project_root}'
            if pid == 321
            else f'/usr/bin/python /opt/ccb/lib/ccbd/keeper_main.py --project {project_root}'
            if pid == 654
            else ''
        ),
    )
    monkeypatch.setattr('cli.services.kill.is_pid_alive', lambda pid: pid in {321, 654})
    monkeypatch.setattr(
        'cli.services.kill.terminate_pid_tree',
        lambda pid, timeout_s, is_pid_alive_fn: terminated.append(pid) or True,
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=False))
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())
    monkeypatch.setattr(
        'cli.services.kill.TmuxCleanupHistoryStore',
        lambda paths: type('Store', (), {'append': staticmethod(lambda event: None)})(),
    )

    summary = kill_project(context, command)

    assert summary.state == 'unmounted'
    assert terminated == [321, 654]


def test_shutdown_daemon_terminates_lingering_ccbd_pid(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-daemon-pid'
    project_root.mkdir(parents=True, exist_ok=True)
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)

    lease = SimpleNamespace(
        mount_state=SimpleNamespace(value='unmounted'),
        ccbd_pid=321,
        daemon_instance_id='daemon-a',
    )
    mark_calls: list[dict[str, object]] = []
    manager = SimpleNamespace(
        mark_unmounted=lambda **kwargs: mark_calls.append(dict(kwargs)) or lease,
        load_state=lambda: lease,
    )
    inspection = SimpleNamespace(
        socket_connectable=True,
        pid_alive=True,
        lease=lease,
    )
    client_calls: list[str] = []
    captured: dict[str, float | None] = {}
    terminated: list[int] = []

    class FakeClient:
        def __init__(self, _path, *, timeout_s=None):
            captured['timeout_s'] = timeout_s

        def shutdown(self):
            client_calls.append('shutdown')

    monkeypatch.setattr('cli.services.daemon.inspect_daemon', lambda context: (manager, None, inspection))
    monkeypatch.setattr('cli.services.daemon.CcbdClient', FakeClient)
    monkeypatch.setattr('cli.services.daemon._wait_for_pid_exit', lambda pid, timeout_s: False)
    monkeypatch.setattr('cli.services.daemon.is_pid_alive', lambda pid: False)
    monkeypatch.setattr(
        'cli.services.daemon.terminate_pid_tree',
        lambda pid, timeout_s, is_pid_alive_fn: terminated.append(pid) or True,
    )

    summary = shutdown_daemon(context, force=False)

    assert client_calls == ['shutdown']
    assert captured['timeout_s'] is None
    assert terminated == [321]
    assert mark_calls == [
        {
            'expected_pid': 321,
            'expected_daemon_instance_id': 'daemon-a',
        }
    ]
    assert summary.state == 'unmounted'


def test_shutdown_daemon_finishes_when_socket_disappears_after_intent(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project_root = tmp_path / 'repo-kill-daemon-socket-race'
    project_root.mkdir(parents=True, exist_ok=True)
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)

    lease = SimpleNamespace(
        mount_state=SimpleNamespace(value='unmounted'),
        ccbd_pid=0,
        daemon_instance_id='daemon-a',
    )
    manager = SimpleNamespace(
        mark_unmounted=lambda **kwargs: lease,
        load_state=lambda: lease,
    )
    inspection = SimpleNamespace(
        phase='unmounted',
        socket_connectable=True,
        pid_alive=False,
        lease=lease,
    )
    client_calls: list[str] = []

    class DisappearingClient:
        def __init__(self, _path, *, timeout_s=None):
            pass

        def shutdown(self):
            client_calls.append('shutdown')
            cause = FileNotFoundError(2, 'No such file or directory')
            raise CcbdClientError(str(cause)) from cause

    monkeypatch.setattr('cli.services.daemon.inspect_daemon', lambda context: (manager, None, inspection))
    monkeypatch.setattr('cli.services.daemon.CcbdClient', DisappearingClient)
    monkeypatch.setattr('cli.services.daemon._wait_for_keeper_exit', lambda context, timeout_s: True)

    summary = shutdown_daemon(context, force=False)

    assert client_calls == ['shutdown']
    assert summary.state == 'unmounted'


def test_shutdown_daemon_does_not_unmount_replaced_lease_holder(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-daemon-replaced'
    project_root.mkdir(parents=True, exist_ok=True)
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=False)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)

    inspected_lease = SimpleNamespace(
        mount_state=SimpleNamespace(value='mounted'),
        ccbd_pid=321,
        daemon_instance_id='daemon-a',
    )
    replacement_lease = SimpleNamespace(
        mount_state=SimpleNamespace(value='mounted'),
        ccbd_pid=654,
        daemon_instance_id='daemon-b',
    )
    mark_calls: list[dict[str, object]] = []

    def _mark_unmounted(**kwargs):
        mark_calls.append(dict(kwargs))
        raise RuntimeError('ccbd lease holder changed')

    manager = SimpleNamespace(
        mark_unmounted=_mark_unmounted,
        load_state=lambda: replacement_lease,
    )
    inspection = SimpleNamespace(
        socket_connectable=False,
        pid_alive=False,
        lease=inspected_lease,
    )

    monkeypatch.setattr('cli.services.daemon.inspect_daemon', lambda context: (manager, None, inspection))
    monkeypatch.setattr('cli.services.daemon._wait_for_keeper_exit', lambda context, timeout_s: True)
    monkeypatch.setattr('cli.services.daemon.is_pid_alive', lambda pid: False)

    summary = shutdown_daemon(context, force=False)

    assert mark_calls == [
        {
            'expected_pid': 321,
            'expected_daemon_instance_id': 'daemon-a',
        }
    ]
    assert summary.state == 'mounted'


def test_kill_project_force_ignores_invalid_runtime_file_for_unknown_agent(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-invalid-extra-runtime'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=True)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)

    invalid_runtime = context.paths.agent_runtime_path('legacy')
    invalid_runtime.parent.mkdir(parents=True, exist_ok=True)
    invalid_runtime.write_text('{"agent_name":"legacy"}\n', encoding='utf-8')

    monkeypatch.setattr('cli.services.kill.connect_mounted_daemon', lambda context, allow_restart_stale: (_ for _ in ()).throw(CcbdServiceError('down')))
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=False))
    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())
    monkeypatch.setattr(
        'cli.services.kill.TmuxCleanupHistoryStore',
        lambda paths: type('Store', (), {'append': staticmethod(lambda event: None)})(),
    )

    summary = kill_project(context, command)

    assert summary.state == 'unmounted'


def test_kill_project_fallback_writes_shutdown_report(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-report-fallback'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=True)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    AgentRuntimeStore(context.paths).save(
        AgentRuntime(
            agent_name='demo',
            state=AgentState.STOPPED,
            pid=None,
            started_at='2026-04-03T00:00:00Z',
            last_seen_at='2026-04-03T00:00:01Z',
            runtime_ref=None,
            session_ref=None,
            workspace_path=str(context.paths.workspace_path('demo')),
            project_id=context.project.project_id,
            backend_type='tmux',
            queue_depth=0,
            socket_path=None,
            health='stopped',
            desired_state='stopped',
            reconcile_state='stopped',
        )
    )

    monkeypatch.setattr('cli.services.kill.connect_mounted_daemon', lambda context, allow_restart_stale: (_ for _ in ()).throw(CcbdServiceError('down')))
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=False))
    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())
    monkeypatch.setattr(
        'cli.services.kill.TmuxCleanupHistoryStore',
        lambda paths: type('Store', (), {'append': staticmethod(lambda event: None)})(),
    )

    kill_project(context, command)
    report = CcbdShutdownReportStore(context.paths).load()

    assert report is not None
    assert report.trigger == 'kill_fallback'
    assert report.reason == 'kill'
    assert report.status == 'ok'


def test_kill_project_fallback_still_cleans_external_tmux_after_namespace_destroy(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-namespace-first'
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    command = ParsedKillCommand(project=None, force=True)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)

    monkeypatch.setattr('cli.services.kill.connect_mounted_daemon', lambda context, allow_restart_stale: (_ for _ in ()).throw(CcbdServiceError('down')))
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=True))
    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr(
        'cli.services.kill.cleanup_project_tmux_orphans_by_socket',
        lambda **kwargs: (
            ProjectTmuxCleanupSummary(
                socket_name=None,
                owned_panes=('%7',),
                active_panes=(),
                orphaned_panes=('%7',),
                killed_panes=('%7',),
            ),
        ),
    )

    summary = kill_project(context, command)

    assert len(summary.cleanup_summaries) == 1
    assert summary.cleanup_summaries[0].killed_panes == ('%7',)


def test_kill_project_force_prunes_missing_registered_project_worktrees(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-kill-prune-worktree'
    project_root.mkdir(parents=True, exist_ok=True)
    (project_root / 'README.md').write_text('hello\n', encoding='utf-8')
    subprocess.run(['git', 'init'], cwd=project_root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=project_root, check=True)
    subprocess.run(['git', 'config', 'user.name', 'Test User'], cwd=project_root, check=True)
    subprocess.run(['git', 'add', '.'], cwd=project_root, check=True)
    subprocess.run(['git', 'commit', '-m', 'init'], cwd=project_root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    (project_root / '.ccb' / 'ccb.config').write_text('agent1:codex\n', encoding='utf-8')
    bootstrap_project(project_root)

    command = ParsedKillCommand(project=None, force=True)
    context = CliContextBuilder().build(command, cwd=project_root, bootstrap_if_missing=False)
    plan = WorkspacePlanner().plan(_git_worktree_spec(), context.project)
    WorkspaceMaterializer().materialize(plan)
    shutil.rmtree(plan.workspace_path)

    monkeypatch.setattr('cli.services.kill.connect_mounted_daemon', lambda context, allow_restart_stale: (_ for _ in ()).throw(CcbdServiceError('down')))
    monkeypatch.setattr('cli.services.kill.ProjectNamespaceController', _namespace_controller(destroyed=False))
    monkeypatch.setattr(
        'cli.services.kill.shutdown_daemon',
        lambda context, force: KillSummary(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        ),
    )
    monkeypatch.setattr('cli.services.kill.set_tmux_ui_active', lambda active: None)
    monkeypatch.setattr('cli.services.kill.cleanup_project_tmux_orphans_by_socket', lambda **kwargs: ())
    monkeypatch.setattr(
        'cli.services.kill.TmuxCleanupHistoryStore',
        lambda paths: type('Store', (), {'append': staticmethod(lambda event: None)})(),
    )

    summary = kill_project(context, command)

    assert summary.state == 'unmounted'
    worktrees = subprocess.run(
        ['git', '-C', str(project_root), 'worktree', 'list', '--porcelain'],
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ).stdout
    assert str(plan.workspace_path) not in worktrees
