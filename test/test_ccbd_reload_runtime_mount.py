from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agents.config_loader import load_project_config
from agents.models import AgentRuntime, AgentState
from ccbd.app import CcbdApp
from ccbd.app_runtime.service_graph import CcbdServiceGraphDependencies, build_ccbd_service_graph
from ccbd.lifecycle_report_store import CcbdShutdownReportStore, CcbdStartupReportStore
from ccbd.metrics import ControlPlaneMetrics
from ccbd.models import CcbdStartupAgentResult
from ccbd.project_view import ProjectViewStateStore
from ccbd.reload_runtime_move import run_moved_agent_runtime_updates
from ccbd.reload_runtime_mount import run_additive_agent_mounts
from ccbd.reload_apply_runtime import run_runtime_mount
from ccbd.services import CcbdLifecycleStore, MountManager, OwnershipGuard, SnapshotWriter
from ccbd.services.project_namespace import ProjectNamespaceController
from ccbd.services.project_namespace_state import ProjectNamespaceStateStore
from ccbd.services.start_policy import CcbdStartPolicy, CcbdStartPolicyStore
from ccbd.start_flow_runtime import StartFlowSummary
from fault_injection import FaultInjectionService
from provider_core.catalog import build_default_provider_catalog
from provider_execution.registry import build_default_execution_registry
from provider_execution.service import ExecutionService
from provider_execution.state_store import ExecutionStateStore
from storage.atomic import atomic_write_json
from storage.paths import PathLayout


BASE_CONFIG = """version = 2
entry_window = "main"

[windows]
main = "agent1:codex, agent2:claude"

[ui.sidebar]
mode = "every_window"
width = "15%"
bottom_height = 20
"""

ADD_AGENT_CONFIG = BASE_CONFIG.replace(
    'agent1:codex, agent2:claude',
    'agent1:codex, (agent2:claude; agent3:codex)',
)

ADD_AGENT_WITH_EXTRA_RUNTIME_CONFIG = BASE_CONFIG.replace(
    'agent1:codex, agent2:claude',
    'agent1:codex, agent2:claude, agent4:codex, agent3:codex',
)

NOW = '2026-05-29T00:00:00Z'


def test_additive_runtime_mount_helper_mounts_only_new_agent(tmp_path: Path, monkeypatch) -> None:
    project_root = _project(tmp_path / 'repo-runtime-mount', ADD_AGENT_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    patch_result = _patch_result(agent_panes={'agent3': '%3'})
    namespace = _namespace(app)
    calls: list[dict[str, object]] = []
    _forbid_transaction_side_effects(app, monkeypatch)
    _forbid_namespace_recreate_paths(app, monkeypatch)

    def _fake_start_flow(**kwargs):
        calls.append(kwargs)
        assert kwargs['runtime_service'] is graph.runtime_service
        assert kwargs['requested_agents'] == ('agent3',)
        assert kwargs['namespace_agent_panes'] == {'agent3': '%3'}
        assert kwargs['cleanup_tmux_orphans'] is False
        assert kwargs['interactive_tmux_layout'] is True
        assert kwargs['restore'] is True
        assert kwargs['auto_permission'] is True
        kwargs['runtime_service'].attach(
            agent_name='agent3',
            workspace_path=str(app.paths.workspace_path('agent3')),
            backend_type='pane-backed',
            runtime_ref='tmux:%3',
            session_ref='session-agent3',
            health='healthy',
            provider='codex',
            terminal_backend='tmux',
            pane_id='%3',
            active_pane_id='%3',
            pane_state='alive',
            tmux_socket_path=namespace.tmux_socket_path,
            tmux_window_name='main',
            slot_key='agent3',
            window_id=namespace.workspace_window_id,
            workspace_epoch=namespace.workspace_epoch,
            lifecycle_state='idle',
            managed_by='ccbd',
            binding_source='provider-session',
        )
        return StartFlowSummary(
            project_root=str(project_root),
            project_id=app.project_id,
            started=('agent3',),
            socket_path=str(app.paths.ccbd_socket_path),
            actions_taken=('use_namespace_topology:agent3', 'launch_runtime:agent3'),
            agent_results=(
                CcbdStartupAgentResult(
                    agent_name='agent3',
                    provider='codex',
                    action='launched',
                    health='healthy',
                    workspace_path=str(app.paths.workspace_path('agent3')),
                    runtime_ref='tmux:%3',
                    session_ref='session-agent3',
                    lifecycle_state='idle',
                    binding_source='provider-session',
                    terminal_backend='tmux',
                    tmux_socket_path=namespace.tmux_socket_path,
                    tmux_window_name='main',
                    pane_id='%3',
                    active_pane_id='%3',
                    pane_state='alive',
                ),
            ),
        )

    before_agent1 = graph.registry.get('agent1').to_record()
    before_agent2 = graph.registry.get('agent2').to_record()

    result = run_additive_agent_mounts(
        app,
        graph,
        namespace=namespace,
        patch_result=patch_result,
        run_start_flow_fn=_fake_start_flow,
    )

    assert result.status == 'mounted'
    assert result.requested_agents == ('agent3',)
    assert result.mounted_agents == ('agent3',)
    assert result.runtime_authority_written_agents == ('agent3',)
    assert result.preserved_runtime_unchanged_agents == ('agent1', 'agent2')
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False
    assert result.diagnostics['cleanup_tmux_orphans'] is False
    assert result.diagnostics['config_watch_started'] is False
    assert graph.registry.get('agent1').to_record() == before_agent1
    assert graph.registry.get('agent2').to_record() == before_agent2
    assert graph.registry.get('agent3').pane_id == '%3'
    assert calls and calls[0]['project_id'] == app.project_id
    assert app.service_graph.version == 1


def test_additive_runtime_mount_failure_does_not_publish_or_update_lease_lifecycle(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project_root = _project(tmp_path / 'repo-runtime-mount-fail', ADD_AGENT_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    _forbid_transaction_side_effects(app, monkeypatch)
    _forbid_namespace_recreate_paths(app, monkeypatch)

    def _failing_start_flow(**_kwargs):
        raise RuntimeError('provider launch failed')

    result = run_additive_agent_mounts(
        app,
        graph,
        namespace=_namespace(app),
        patch_result=_patch_result(agent_panes={'agent3': '%3'}),
        run_start_flow_fn=_failing_start_flow,
    )

    assert result.status == 'failed'
    assert result.partial is False
    assert result.runtime_authority_written_agents == ()
    assert result.diagnostics['reason'] == 'runtime_mount_failed'
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False
    assert graph.registry.get('agent3') is None
    assert app.service_graph.version == 1


def test_additive_runtime_mount_partial_failure_writes_only_new_agent_authority(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project_root = _project(tmp_path / 'repo-runtime-mount-partial-fail', ADD_AGENT_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    _forbid_transaction_side_effects(app, monkeypatch)
    _forbid_namespace_recreate_paths(app, monkeypatch)
    before_agent1 = graph.registry.get('agent1').to_record()
    before_agent2 = graph.registry.get('agent2').to_record()

    def _partially_failing_start_flow(**kwargs):
        kwargs['runtime_service'].attach(
            agent_name='agent3',
            workspace_path=str(app.paths.workspace_path('agent3')),
            backend_type='pane-backed',
            runtime_ref='tmux:%3',
            session_ref='session-agent3',
            health='degraded',
            provider='codex',
            pane_id='%3',
            active_pane_id='%3',
            lifecycle_state='degraded',
            managed_by='ccbd',
            binding_source='provider-session',
        )
        raise RuntimeError('provider degraded after authority write')

    result = run_additive_agent_mounts(
        app,
        graph,
        namespace=_namespace(app),
        patch_result=_patch_result(agent_panes={'agent3': '%3'}),
        run_start_flow_fn=_partially_failing_start_flow,
    )

    assert result.status == 'failed'
    assert result.partial is True
    assert result.runtime_authority_written_agents == ('agent3',)
    assert result.diagnostics['runtime_authority_scope'] == 'new_agents_only'
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False
    assert graph.registry.get('agent1').to_record() == before_agent1
    assert graph.registry.get('agent2').to_record() == before_agent2
    assert graph.registry.get('agent3').pane_id == '%3'
    assert app.service_graph.version == 1


def test_additive_runtime_mount_blocks_preserved_agent_target_without_mutation(tmp_path: Path) -> None:
    project_root = _project(tmp_path / 'repo-runtime-mount-preserved', ADD_AGENT_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')

    result = run_additive_agent_mounts(
        app,
        graph,
        namespace=_namespace(app),
        patch_result=_patch_result(agent_panes={'agent1': '%1'}),
        run_start_flow_fn=lambda **_kwargs: (_ for _ in ()).throw(AssertionError('must not mount preserved agent')),
    )

    assert result.status == 'blocked'
    assert result.diagnostics['reason'] == 'preserved_agent_mount_blocked'
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False
    assert app.service_graph.version == 1


def test_additive_runtime_mount_blocks_agent_with_existing_runtime_authority(tmp_path: Path) -> None:
    project_root = _project(tmp_path / 'repo-runtime-mount-existing', ADD_AGENT_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent3', pane_id='%old')

    result = run_additive_agent_mounts(
        app,
        graph,
        namespace=_namespace(app),
        patch_result=SimpleNamespace(status='applied', agent_panes={'agent3': '%3'}, preserved_before={}),
        run_start_flow_fn=lambda **_kwargs: (_ for _ in ()).throw(AssertionError('must not remount existing runtime')),
    )

    assert result.status == 'blocked'
    assert result.requested_agents == ('agent3',)
    assert result.diagnostics['reason'] == 'runtime_authority_already_exists'
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False
    assert graph.registry.get('agent3').pane_id == '%old'


def test_move_runtime_updates_existing_authority_window_without_remount(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project_root = _project(tmp_path / 'repo-runtime-move', BASE_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, BASE_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    _forbid_transaction_side_effects(app, monkeypatch)
    _forbid_namespace_recreate_paths(app, monkeypatch)
    _ordinary_pane(monkeypatch)
    monkeypatch.setattr('ccbd.reload_runtime_move.measure_moved_pane', _measured('@review', 'review'))
    before_agent1 = graph.registry.get('agent1').to_record()

    result = run_moved_agent_runtime_updates(
        app,
        graph,
        patch_result=SimpleNamespace(
            status='applied',
            moved_agents={'agent2': '%2'},
            moved_agent_windows={'agent2': 'review'},
            preserved_before={'agent1': '%1', 'agent2': '%2'},
        ),
    )

    assert result.status == 'moved'
    assert result.requested_agents == ('agent2',)
    assert result.moved_agents == ('agent2',)
    assert result.runtime_authority_moved_agents == ('agent2',)
    assert result.preserved_runtime_unchanged_agents == ('agent1',)
    assert result.diagnostics['runtime_authority_scope'] == 'moved_agents_only'
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False
    assert graph.registry.get('agent1').to_record() == before_agent1
    moved = graph.registry.get('agent2')
    assert moved.pane_id == '%2'
    assert moved.active_pane_id == '%2'
    assert moved.tmux_window_name == 'review'
    assert app.service_graph.version == 1


def test_runtime_mount_combines_moved_agents_and_new_agent_mount(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project_root = _project(tmp_path / 'repo-runtime-move-and-mount', ADD_AGENT_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    _forbid_transaction_side_effects(app, monkeypatch)
    _forbid_namespace_recreate_paths(app, monkeypatch)
    _ordinary_pane(monkeypatch)
    monkeypatch.setattr('ccbd.reload_runtime_move.measure_moved_pane', _measured('@review', 'review'))
    calls: list[dict[str, object]] = []

    def _fake_start_flow(**kwargs):
        calls.append(kwargs)
        assert kwargs['requested_agents'] == ('agent3',)
        assert kwargs['namespace_agent_panes'] == {'agent3': '%3'}
        kwargs['runtime_service'].attach(
            agent_name='agent3',
            workspace_path=str(app.paths.workspace_path('agent3')),
            backend_type='pane-backed',
            runtime_ref='tmux:%3',
            session_ref='session-agent3',
            health='healthy',
            provider='codex',
            terminal_backend='tmux',
            pane_id='%3',
            active_pane_id='%3',
            pane_state='alive',
            tmux_socket_path=str(app.paths.ccbd_tmux_socket_path),
            tmux_window_name='main',
            slot_key='agent3',
            lifecycle_state='idle',
            managed_by='ccbd',
            binding_source='provider-session',
        )
        return StartFlowSummary(
            project_root=str(project_root),
            project_id=app.project_id,
            started=('agent3',),
            socket_path=str(app.paths.ccbd_socket_path),
        )

    result = run_runtime_mount(
        app,
        graph,
        namespace=_namespace(app),
        namespace_patch=SimpleNamespace(
            status='applied',
            agent_panes={'agent3': '%3'},
            moved_agents={'agent2': '%2'},
            moved_agent_windows={'agent2': 'review'},
            preserved_before={'agent1': '%1', 'agent2': '%2'},
            removed_agents={},
        ),
        run_runtime_mount_fn=None,
        run_start_flow_fn=_fake_start_flow,
    )

    assert result.status == 'mounted'
    assert result.requested_agents == ('agent2', 'agent3')
    assert result.mounted_agents == ('agent3',)
    assert result.runtime_authority_written_agents == ('agent3',)
    assert result.moved_agents == ('agent2',)
    assert result.runtime_authority_moved_agents == ('agent2',)
    assert result.diagnostics['runtime_authority_scope'] == 'moved_and_new_agents'
    assert calls and calls[0]['namespace_agent_panes'] == {'agent3': '%3'}
    mounted = graph.registry.get('agent3')
    assert mounted is not None
    assert mounted.pane_id == '%3'
    moved = graph.registry.get('agent2')
    assert moved.pane_id == '%2'
    assert moved.active_pane_id == '%2'
    assert moved.tmux_window_name == 'review'


def test_additive_runtime_mount_reuses_retired_same_name_runtime_residue(tmp_path: Path) -> None:
    project_root = _project(tmp_path / 'repo-runtime-mount-retired-residue', ADD_AGENT_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    old = _seed_runtime(graph.runtime_service, 'agent3', pane_id='%old')
    graph.registry.upsert_authority(
        replace(
            old,
            state=AgentState.STOPPED,
            pid=None,
            runtime_ref=None,
            session_ref=None,
            socket_path=None,
            health='stopped',
            runtime_pid=None,
            pane_id=None,
            active_pane_id=None,
            pane_state=None,
            desired_state='stopped',
            reconcile_state='stopped',
            session_file=str(app.paths.ccb_dir / '.codex-agent3-session'),
            session_id='old-session-id',
        )
    )

    def _fake_start_flow(**kwargs):
        kwargs['runtime_service'].attach(
            agent_name='agent3',
            workspace_path=str(app.paths.workspace_path('agent3')),
            backend_type='pane-backed',
            runtime_ref='tmux:%3',
            session_ref='session-agent3-new',
            health='healthy',
            provider='codex',
            terminal_backend='tmux',
            pane_id='%3',
            active_pane_id='%3',
            pane_state='alive',
            tmux_socket_path=str(app.paths.ccbd_tmux_socket_path),
            tmux_window_name='main',
            slot_key='agent3',
            lifecycle_state='idle',
            managed_by='ccbd',
            binding_source='provider-session',
        )
        return StartFlowSummary(
            project_root=str(project_root),
            project_id=app.project_id,
            started=('agent3',),
            socket_path=str(app.paths.ccbd_socket_path),
        )

    result = run_additive_agent_mounts(
        app,
        graph,
        namespace=_namespace(app),
        patch_result=SimpleNamespace(status='applied', agent_panes={'agent3': '%3'}, preserved_before={}),
        run_start_flow_fn=_fake_start_flow,
    )

    assert result.status == 'mounted'
    assert result.requested_agents == ('agent3',)
    assert result.mounted_agents == ('agent3',)
    assert result.runtime_authority_written_agents == ('agent3',)
    assert result.diagnostics['reason'] is None
    mounted = graph.registry.get('agent3')
    assert mounted.state is AgentState.IDLE
    assert mounted.desired_state == 'mounted'
    assert mounted.runtime_ref == 'tmux:%3'
    assert mounted.session_ref == 'session-agent3-new'
    assert mounted.session_file == str(app.paths.ccb_dir / '.codex-agent3-session')
    assert mounted.session_id == 'old-session-id'
    assert mounted.pane_id == '%3'


def test_additive_runtime_mount_detects_preserved_runtime_authority_change(tmp_path: Path) -> None:
    project_root = _project(tmp_path / 'repo-runtime-mount-preserved-change', ADD_AGENT_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')

    def _bad_start_flow(**kwargs):
        current = kwargs['runtime_service']._registry.get('agent2')
        kwargs['runtime_service'].mutate_runtime_authority(current, pane_id='%99')
        kwargs['runtime_service'].attach(
            agent_name='agent3',
            workspace_path=str(app.paths.workspace_path('agent3')),
            backend_type='pane-backed',
            runtime_ref='tmux:%3',
            session_ref='session-agent3',
            health='healthy',
            provider='codex',
            pane_id='%3',
            active_pane_id='%3',
            lifecycle_state='idle',
            managed_by='ccbd',
            binding_source='provider-session',
        )
        return StartFlowSummary(
            project_root=str(project_root),
            project_id=app.project_id,
            started=('agent3',),
            socket_path=str(app.paths.ccbd_socket_path),
        )

    result = run_additive_agent_mounts(
        app,
        graph,
        namespace=_namespace(app),
        patch_result=_patch_result(agent_panes={'agent3': '%3'}),
        run_start_flow_fn=_bad_start_flow,
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'preserved_runtime_authority_changed'
    assert result.diagnostics['runtime_authority_scope'] == 'preserved_agent_changed'
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False


def test_additive_runtime_mount_guards_existing_non_target_runtime_authority(tmp_path: Path) -> None:
    project_root = _project(
        tmp_path / 'repo-runtime-mount-non-target-change',
        ADD_AGENT_WITH_EXTRA_RUNTIME_CONFIG,
    )
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, ADD_AGENT_WITH_EXTRA_RUNTIME_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    _seed_runtime(graph.runtime_service, 'agent4', pane_id='%4')

    def _bad_start_flow(**kwargs):
        current = kwargs['runtime_service']._registry.get('agent4')
        kwargs['runtime_service'].mutate_runtime_authority(current, pane_id='%44')
        kwargs['runtime_service'].attach(
            agent_name='agent3',
            workspace_path=str(app.paths.workspace_path('agent3')),
            backend_type='pane-backed',
            runtime_ref='tmux:%3',
            session_ref='session-agent3',
            health='healthy',
            provider='codex',
            pane_id='%3',
            active_pane_id='%3',
            lifecycle_state='idle',
            managed_by='ccbd',
            binding_source='provider-session',
        )
        return StartFlowSummary(
            project_root=str(project_root),
            project_id=app.project_id,
            started=('agent3',),
            socket_path=str(app.paths.ccbd_socket_path),
        )

    result = run_additive_agent_mounts(
        app,
        graph,
        namespace=_namespace(app),
        patch_result=_patch_result(agent_panes={'agent3': '%3'}),
        run_start_flow_fn=_bad_start_flow,
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'preserved_runtime_authority_changed'
    assert result.diagnostics['preserved_runtime_changed_agents'] == ['agent4']
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False


def test_additive_runtime_mount_blocks_foreign_namespace_project(tmp_path: Path) -> None:
    project_root = _project(tmp_path / 'repo-runtime-mount-foreign-namespace', ADD_AGENT_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    namespace = _namespace(app)
    namespace.project_id = 'foreign-project'

    result = run_additive_agent_mounts(
        app,
        graph,
        namespace=namespace,
        patch_result=_patch_result(agent_panes={'agent3': '%3'}),
        run_start_flow_fn=lambda **_kwargs: (_ for _ in ()).throw(AssertionError('must not mount foreign namespace')),
    )

    assert result.status == 'blocked'
    assert result.diagnostics['reason'] == 'namespace_project_mismatch'
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False


def test_project_reload_non_dry_run_no_change_noops_after_runtime_mount_helper(tmp_path: Path) -> None:
    project_root = _project(tmp_path / 'repo-runtime-mount-block-no-change', BASE_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    old_graph = app.service_graph

    payload = app.socket_server._handlers['project_reload_config']({'dry_run': False})

    assert payload['status'] == 'noop'
    assert payload['stage'] == 'no_op'
    assert payload['plan_class'] == 'no_change'
    assert payload['diagnostics']['reason'] == 'no_change'
    assert payload['diagnostics']['graph_published'] is False
    assert payload['diagnostics']['reason'] == 'no_change'
    assert app.service_graph is old_graph
    assert app.control_plane_metrics.last_reload_duration_s is not None


def _build_graph(app: CcbdApp, config_text: str, *, version: int):
    config = load_project_config(_project(app.project_root, config_text)).config
    return build_ccbd_service_graph(
        CcbdServiceGraphDependencies(
            project_root=app.project_root,
            project_id=app.project_id,
            paths=app.paths,
            config=config,
            provider_catalog=build_default_provider_catalog(),
            mount_manager=MountManager(app.paths, clock=app.clock),
            lifecycle_store=CcbdLifecycleStore(app.paths),
            restore_store=app.restore_store,
            namespace_state_store=ProjectNamespaceStateStore(app.paths),
            project_view_state_store=ProjectViewStateStore(app.paths, project_id=app.project_id),
            project_namespace=ProjectNamespaceController(app.paths, app.project_id, clock=app.clock),
            ownership_guard=OwnershipGuard(app.paths, app.mount_manager, clock=app.clock),
            startup_report_store=CcbdStartupReportStore(app.paths),
            shutdown_report_store=CcbdShutdownReportStore(app.paths),
            start_policy_store=_start_policy_store(app.paths),
            execution_service=ExecutionService(
                build_default_execution_registry(),
                clock=app.clock,
                state_store=ExecutionStateStore(app.paths),
                fault_injection=FaultInjectionService(app.paths, clock=app.clock),
            ),
            snapshot_writer=SnapshotWriter(app.paths, clock=app.clock),
            control_plane_metrics=ControlPlaneMetrics(),
            clock=app.clock,
            request_timeout_s=0.0,
            daemon_generation_getter=lambda: None,
            mount_missing_runtime_fn=lambda _agent_name: False,
            supervision_suspended_fn=lambda: False,
            version=version,
        )
    )


def _seed_runtime(runtime_service, agent_name: str, *, pane_id: str) -> AgentRuntime:
    return runtime_service.attach(
        agent_name=agent_name,
        workspace_path=str(runtime_service._layout.workspace_path(agent_name)),
        backend_type='pane-backed',
        runtime_ref=f'tmux:{pane_id}',
        session_ref=f'session-{agent_name}',
        health='healthy',
        provider='codex',
        terminal_backend='tmux',
        pane_id=pane_id,
        active_pane_id=pane_id,
        pane_state='alive',
        tmux_socket_path=str(runtime_service._layout.ccbd_tmux_socket_path),
        tmux_window_name='main',
        slot_key=agent_name,
        lifecycle_state='idle',
        managed_by='ccbd',
        binding_source='provider-session',
    )


def _patch_result(*, agent_panes: dict[str, str]):
    return SimpleNamespace(
        status='applied',
        agent_panes=agent_panes,
        preserved_before={'agent1': '%1', 'agent2': '%2'},
    )


def _namespace(app: CcbdApp):
    return SimpleNamespace(
        project_id=app.project_id,
        namespace_epoch=3,
        tmux_socket_path=str(app.paths.ccbd_tmux_socket_path),
        tmux_session_name=app.paths.ccbd_tmux_session_name,
        workspace_window_name='main',
        workspace_window_id='@main',
        workspace_epoch=1,
        ui_attachable=True,
    )


def _start_policy_store(paths: PathLayout) -> CcbdStartPolicyStore:
    store = CcbdStartPolicyStore(paths)
    store.save(
        CcbdStartPolicy(
            project_id='proj-test',
            auto_permission=True,
            recovery_restore=True,
            last_started_at=NOW,
            source='test',
        )
    )
    return store


def _forbid_transaction_side_effects(app: CcbdApp, monkeypatch) -> None:
    def _fail(*_args, **_kwargs):
        raise AssertionError('runtime mount helper must not publish graph or write lease/lifecycle')

    monkeypatch.setattr(app, 'publish_service_graph', _fail, raising=False)
    monkeypatch.setattr(app.mount_manager, 'mark_mounted', _fail, raising=False)
    monkeypatch.setattr(app.lifecycle_store, 'save', _fail, raising=False)


def _forbid_namespace_recreate_paths(app: CcbdApp, monkeypatch) -> None:
    def _fail(*_args, **_kwargs):
        raise AssertionError('runtime mount helper must not call full namespace mutation paths')

    for method_name in ('ensure', 'destroy', 'reflow_workspace'):
        monkeypatch.setattr(app.project_namespace, method_name, _fail, raising=False)
    monkeypatch.setattr('ccbd.services.project_namespace_runtime.ensure.ensure_project_namespace', _fail, raising=False)
    monkeypatch.setattr('ccbd.services.project_namespace_runtime.backend.kill_server', _fail, raising=False)
    monkeypatch.setattr('ccbd.services.project_namespace_runtime.backend.kill_window', _fail, raising=False)
    monkeypatch.setattr('ccbd.services.project_namespace_runtime.reflow.reflow_project_workspace', _fail, raising=False)


def _project(project_root: Path, config_text: str) -> Path:
    project_root.mkdir(parents=True, exist_ok=True)
    config_path = project_root / '.ccb' / 'ccb.config'
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(config_text, encoding='utf-8')
    return project_root


# --- the same-supervisor checkpoint transition behind a move -----------------------------------

_WORKER_POLICY = SimpleNamespace(
    supported=lambda provider: provider in ('claude', 'codex'),
    mode=lambda spec: 'auto',
    signature=lambda spec: 'sig-' + str(getattr(spec, 'name', '')),
)


def _checkpoint_record(app, graph, agent_name: str, *, launch: str) -> dict:
    runtime = graph.registry.get(agent_name)
    identity = {
        'project_id': runtime.project_id, 'actor': agent_name, 'launch': launch,
        'cwd': str(app.paths.workspace_path(agent_name)), 'daemon': runtime.daemon_generation,
        'signature': 'sig-' + agent_name, 'owner': 777, 'born_at': 444,
        'pane': runtime.pane_id, 'binding': runtime.binding_generation,
        'runtime': runtime.runtime_generation, 'socket': runtime.tmux_socket_path,
    }
    return dict(binding=identity, phase='hibernated',
                checkpoint=dict(session_id='native', revision='rev'), previous=None)


def _write_checkpoint(app, graph, agent_name: str, record: dict) -> Path:
    path = graph.runtime_service._layout.agent_dir(agent_name) / 'hibernation.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, record)
    return path


def _proven_binding(record: dict):
    return SimpleNamespace(identity=record['binding'])


def _measured(window_id: str, name: str):
    return lambda socket_path, pane_id: {'window_id': window_id, 'window_name': name, 'ccb_window': name}


def _measured_by_pane(mapping: dict):
    def measure(socket_path, pane_id):
        name, window_id = mapping[str(pane_id)]
        return {'window_id': window_id, 'window_name': name, 'ccb_window': name}

    return measure


def _select_worker_policy(monkeypatch) -> None:
    from ccbd.services.dispatcher_runtime.residency_runtime import managed as m
    monkeypatch.setattr(m, '_policy', lambda: _WORKER_POLICY)


def _ordinary_pane(monkeypatch) -> None:
    """The moved agent is no residency family's worker: an ordinary pane, no record to carry."""
    from ccbd.services.dispatcher_runtime.residency_runtime import managed as m
    monkeypatch.setattr(m, 'selected', lambda source, name: False)


def test_move_runtime_updates_rebases_the_checkpoint_of_the_proven_supervisor(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project_root = _project(tmp_path / 'repo-move-rebase', BASE_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, BASE_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    _select_worker_policy(monkeypatch)
    record = _checkpoint_record(app, graph, 'agent2', launch='ccb-agent2-l1')
    path = _write_checkpoint(app, graph, 'agent2', record)
    monkeypatch.setattr('ccbd.reload_runtime_move_checkpoint._binding', lambda source, name: _proven_binding(record))
    monkeypatch.setattr('ccbd.reload_runtime_move.measure_moved_pane', _measured('@review', 'review'))

    result = run_moved_agent_runtime_updates(
        app,
        graph,
        patch_result=SimpleNamespace(
            status='applied',
            moved_agents={'agent2': '%2'},
            moved_agent_windows={'agent2': 'review'},
            preserved_before={'agent1': '%1', 'agent2': '%2'},
        ),
    )

    assert result.status == 'moved'
    assert result.summary['checkpoint_move']['agent2']['checkpoint'] == {'state': 'rebound'}
    moved = graph.registry.get('agent2')
    assert (moved.tmux_window_name, moved.tmux_window_id) == ('review', '@review')
    assert (moved.binding_generation, moved.runtime_generation) == (2, 2)
    rebased = json.loads(path.read_text(encoding='utf-8'))
    assert rebased['binding']['binding'] == 2 and rebased['binding']['runtime'] == 2
    assert rebased['binding']['pane'] == '%2' and rebased['binding']['launch'] == 'ccb-agent2-l1'
    # Phase, checkpoint and previous are preserved exactly; nothing else in the record moved.
    assert (rebased['phase'], rebased['checkpoint'], rebased['previous']) == (
        record['phase'], record['checkpoint'], record['previous'])
    assert app.service_graph.version == 1


def test_move_runtime_updates_refuses_a_foreign_checkpoint_record(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from ccbd.reload_runtime_move_checkpoint import capture_moved_checkpoint

    project_root = _project(tmp_path / 'repo-move-foreign', BASE_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, BASE_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    _select_worker_policy(monkeypatch)
    record = _checkpoint_record(app, graph, 'agent2', launch='ccb-agent2-l1')
    foreign = dict(record, binding=dict(record['binding'], launch='ccb-agent2-earlier'))
    path = _write_checkpoint(app, graph, 'agent2', foreign)
    monkeypatch.setattr('ccbd.reload_runtime_move_checkpoint._binding', lambda source, name: _proven_binding(record))
    monkeypatch.setattr('ccbd.reload_runtime_move.measure_moved_pane', _measured('@review', 'review'))

    result = run_moved_agent_runtime_updates(
        app,
        graph,
        patch_result=SimpleNamespace(
            status='applied',
            moved_agents={'agent2': '%2'},
            moved_agent_windows={'agent2': 'review'},
            preserved_before={'agent1': '%1', 'agent2': '%2'},
        ),
    )

    # A foreign predecessor is a refusal, not evidence: the move may not publish
    # an authority epoch above a record its owner did not name.
    assert result.status == 'blocked'
    assert result.diagnostics['reason'] == 'checkpoint_move_refused'
    assert result.diagnostics['message'] == 'checkpoint_owner_changed'
    assert result.diagnostics['graph_published'] is False
    # The foreign record is byte-identical and the authority never advanced:
    # its refusal stays exactly as it was.
    assert json.loads(path.read_text(encoding='utf-8')) == foreign
    moved = graph.registry.get('agent2')
    assert (moved.tmux_window_name, moved.binding_generation) == ('main', 1)
    assert app.service_graph.version == 1


def test_move_runtime_updates_refuses_an_unmeasured_destination(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from ccbd.reload_runtime_move_checkpoint import capture_moved_checkpoint

    project_root = _project(tmp_path / 'repo-move-unmeasured', BASE_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, BASE_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    _forbid_transaction_side_effects(app, monkeypatch)
    _ordinary_pane(monkeypatch)
    monkeypatch.setattr('ccbd.reload_runtime_move.measure_moved_pane', lambda socket_path, pane_id: None)

    result = run_moved_agent_runtime_updates(
        app,
        graph,
        patch_result=SimpleNamespace(
            status='applied',
            moved_agents={'agent2': '%2'},
            moved_agent_windows={'agent2': 'review'},
            preserved_before={'agent1': '%1', 'agent2': '%2'},
        ),
    )

    assert result.status == 'blocked'
    assert result.diagnostics['reason'] == 'checkpoint_move_refused'
    assert result.diagnostics['message'] == 'move_destination_unmeasured'
    moved = graph.registry.get('agent2')
    assert (moved.tmux_window_name, moved.tmux_window_id, moved.binding_generation) == ('main', None, 1)


def test_move_runtime_updates_refuses_a_destination_tmux_does_not_confirm(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from ccbd.reload_runtime_move_checkpoint import capture_moved_checkpoint

    project_root = _project(tmp_path / 'repo-move-mismatch', BASE_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, BASE_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    _select_worker_policy(monkeypatch)
    record = _checkpoint_record(app, graph, 'agent2', launch='ccb-agent2-l1')
    path = _write_checkpoint(app, graph, 'agent2', record)
    monkeypatch.setattr('ccbd.reload_runtime_move_checkpoint._binding', lambda source, name: _proven_binding(record))
    monkeypatch.setattr('ccbd.reload_runtime_move.measure_moved_pane', _measured('@elsewhere', 'elsewhere'))

    result = run_moved_agent_runtime_updates(
        app,
        graph,
        patch_result=SimpleNamespace(
            status='applied',
            moved_agents={'agent2': '%2'},
            moved_agent_windows={'agent2': 'review'},
            preserved_before={'agent1': '%1', 'agent2': '%2'},
        ),
    )

    assert result.status == 'blocked'
    assert result.diagnostics['reason'] == 'checkpoint_move_refused'
    assert result.diagnostics['message'] == 'move_destination_mismatch'
    assert result.diagnostics['graph_published'] is False
    # Nothing was mutated: the refusal happened before the registry authority moved.
    assert graph.registry.get('agent2').tmux_window_name == 'main'
    assert graph.registry.get('agent2').binding_generation == 1
    assert json.loads(path.read_text(encoding='utf-8')) == record
    assert app.service_graph.version == 1


def test_move_runtime_updates_compensates_a_completed_rebind_when_a_later_agent_refuses(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import ccbd.reload_runtime_move as move_module
    from ccbd.reload_runtime_move_checkpoint import capture_moved_checkpoint
    from ccbd.services.dispatcher_runtime.residency_runtime.workers import Blocked

    project_root = _project(tmp_path / 'repo-move-compensate', BASE_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, BASE_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    _select_worker_policy(monkeypatch)
    record1 = _checkpoint_record(app, graph, 'agent1', launch='ccb-agent1-l1')
    record2 = _checkpoint_record(app, graph, 'agent2', launch='ccb-agent2-l1')
    path1 = _write_checkpoint(app, graph, 'agent1', record1)
    path2 = _write_checkpoint(app, graph, 'agent2', record2)
    before1 = graph.registry.get('agent1').to_record()
    before2 = graph.registry.get('agent2').to_record()
    bindings = {'agent1': _proven_binding(record1), 'agent2': _proven_binding(record2)}
    monkeypatch.setattr('ccbd.reload_runtime_move_checkpoint._binding', lambda source, name: bindings[name])
    monkeypatch.setattr('ccbd.reload_runtime_move.measure_moved_pane',
                        _measured_by_pane({'%1': ('main', '@main'), '%2': ('review', '@review')}))
    real_authorize = move_module.authorize_moved_runtime_change

    def refuse_second(before, after, **kwargs):
        if kwargs['pane_id'] == '%2':
            raise Blocked('move_owner_changed')
        return real_authorize(before, after, **kwargs)

    monkeypatch.setattr(move_module, 'authorize_moved_runtime_change', refuse_second)

    result = run_moved_agent_runtime_updates(
        app,
        graph,
        patch_result=SimpleNamespace(
            status='applied',
            moved_agents={'agent1': '%1', 'agent2': '%2'},
            moved_agent_windows={'agent1': 'main', 'agent2': 'review'},
            preserved_before={'agent1': '%1', 'agent2': '%2'},
        ),
    )

    assert result.status == 'blocked'
    assert result.diagnostics['reason'] == 'checkpoint_move_refused'
    assert result.diagnostics['message'] == 'move_owner_changed'
    # The completed rebind is compensated to the exact captured predecessor record, and the
    # persisted authority of every mutated agent is restored with it: no moved authority
    # survives above a predecessor record on disk.
    assert json.loads(path1.read_text(encoding='utf-8')) == record1
    assert json.loads(path2.read_text(encoding='utf-8')) == record2
    from agents.store import AgentRuntimeStore
    restored1 = AgentRuntimeStore(graph.runtime_service._layout).load('agent1')
    assert restored1.to_record() == before1
    restored2 = AgentRuntimeStore(graph.runtime_service._layout).load('agent2')
    assert restored2.to_record() == before2
    assert app.service_graph.version == 1


def test_capture_never_touches_a_corrupt_or_symlinked_checkpoint(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from ccbd.reload_runtime_move_checkpoint import capture_moved_checkpoint

    project_root = _project(tmp_path / 'repo-move-capture-refusals', BASE_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, BASE_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    _select_worker_policy(monkeypatch)
    layout = graph.runtime_service._layout
    record = _checkpoint_record(app, graph, 'agent2', launch='ccb-agent2-l1')
    binding = _proven_binding(record)
    monkeypatch.setattr('ccbd.reload_runtime_move_checkpoint._binding', lambda source, name: binding)
    source = SimpleNamespace(_layout=layout, _registry=graph.registry, _config=graph.config)

    path = layout.agent_dir('agent2') / 'hibernation.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{not json', encoding='utf-8')
    captured, evidence = capture_moved_checkpoint(source, 'agent2', layout=layout)
    assert captured is None and evidence['state'] == 'checkpoint_invalid'

    path.write_text(json.dumps(dict(record, phase='resident')), encoding='utf-8')
    captured, evidence = capture_moved_checkpoint(source, 'agent2', layout=layout)
    assert captured is None and evidence['state'] == 'checkpoint_invalid'

    other = layout.agent_dir('agent2') / 'elsewhere.json'
    other.write_text(json.dumps(record), encoding='utf-8')
    path.unlink()
    path.symlink_to(other)
    captured, evidence = capture_moved_checkpoint(source, 'agent2', layout=layout)
    assert captured is None and evidence['state'] == 'checkpoint_invalid'

    path.unlink()
    captured, evidence = capture_moved_checkpoint(source, 'agent2', layout=layout)
    assert captured is None and evidence['state'] == 'no_record'

    atomic_write_json(path, record)
    captured, evidence = capture_moved_checkpoint(source, 'agent2', layout=layout)
    assert captured is not None and evidence['state'] == 'captured'
    assert captured.saved == record and captured.identity == record['binding']


def test_rebind_refuses_a_record_that_changed_since_capture(tmp_path: Path) -> None:
    from ccbd.reload_runtime_move_checkpoint import (
        Blocked,
        MovedCheckpointTransition,
        rebind_moved_checkpoint,
    )

    layout = PathLayout(tmp_path / 'repo-rebind-race')
    path = layout.agent_dir('claude') / 'hibernation.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    saved = dict(binding={'launch': 'l1', 'pane': '%1', 'socket': '/run/tmux.sock'},
                 phase='hibernated', checkpoint=dict(session_id='native'), previous=None)
    atomic_write_json(path, saved)
    transition = MovedCheckpointTransition(agent_name='claude', path=path, saved=saved,
                                           identity=dict(saved['binding']))

    # A concurrent writer rewrote the record between capture and release: nothing is overwritten.
    atomic_write_json(path, dict(saved, checkpoint=dict(session_id='moved-on')))
    with pytest.raises(Blocked, match='checkpoint_owner_changed'):
        rebind_moved_checkpoint(transition, binding_generation=2, runtime_generation=2,
                                pane_id='%1', socket_path='/run/tmux.sock')
    assert json.loads(path.read_text(encoding='utf-8'))['checkpoint'] == {'session_id': 'moved-on'}

    # A record that names another pane is never rewritten either.
    atomic_write_json(path, saved)
    with pytest.raises(Blocked, match='checkpoint_owner_changed'):
        rebind_moved_checkpoint(transition, binding_generation=2, runtime_generation=2,
                                pane_id='%9', socket_path='/run/tmux.sock')
    assert json.loads(path.read_text(encoding='utf-8')) == saved

    rebased = rebind_moved_checkpoint(transition, binding_generation=2, runtime_generation=2,
                                      pane_id='%1', socket_path='/run/tmux.sock')
    assert rebased['binding'] == {'launch': 'l1', 'pane': '%1', 'socket': '/run/tmux.sock',
                                  'binding': 2, 'runtime': 2}
    assert (rebased['phase'], rebased['checkpoint'], rebased['previous']) == (
        saved['phase'], saved['checkpoint'], saved['previous'])


def test_authorize_refuses_any_change_beyond_the_measured_location(tmp_path: Path) -> None:
    from ccbd.reload_runtime_move_checkpoint import authorize_moved_runtime_change
    from ccbd.services.dispatcher_runtime.residency_runtime.workers import Blocked

    project_root = _project(tmp_path / 'repo-move-authorize', BASE_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, BASE_CONFIG, version=2)
    before = _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    epoch = before.binding_generation
    after = replace(before, tmux_window_name='review', tmux_window_id='@review',
                    binding_generation=epoch + 1, runtime_generation=epoch + 1)
    authorize_moved_runtime_change(before, after, pane_id='%2', window_name='review', window_id='@review')

    moved_pane = replace(after, pane_id='%9', active_pane_id='%9')
    with pytest.raises(Blocked, match='move_pane_changed'):
        authorize_moved_runtime_change(before, moved_pane, pane_id='%2', window_name='review', window_id='@review')

    moved_owner = replace(after, runtime_pid=999, pid=999)
    with pytest.raises(Blocked, match='move_owner_changed'):
        authorize_moved_runtime_change(before, moved_owner, pane_id='%2', window_name='review', window_id='@review')

    moved_history = replace(after, session_id='session-elsewhere')
    with pytest.raises(Blocked, match='move_identity_changed'):
        authorize_moved_runtime_change(before, moved_history, pane_id='%2', window_name='review', window_id='@review')

    moved_daemon = replace(after, daemon_generation=(before.daemon_generation or 0) + 1)
    with pytest.raises(Blocked, match='move_daemon_changed'):
        authorize_moved_runtime_change(before, moved_daemon, pane_id='%2', window_name='review', window_id='@review')

    unpaired = replace(after, runtime_generation=epoch + 2)
    with pytest.raises(Blocked, match='move_epoch_not_paired'):
        authorize_moved_runtime_change(before, unpaired, pane_id='%2', window_name='review', window_id='@review')


# --- the move authority journal: admission, compare-guarded rollback, commit --------------------

def _move_patch(*, moved: dict[str, str], windows: dict[str, str], window_ids: dict[str, str] | None = None):
    return SimpleNamespace(
        status='applied',
        moved_agents=moved,
        moved_agent_windows=windows,
        **({'moved_agent_window_ids': window_ids} if window_ids is not None else {}),
        preserved_before={'agent1': '%1', 'agent2': '%2'},
    )


def _proven_move_fixture(tmp_path, monkeypatch, *, config=BASE_CONFIG, name='repo-move-journal'):
    project_root = _project(tmp_path / name, config)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, config, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    _select_worker_policy(monkeypatch)
    record1 = _checkpoint_record(app, graph, 'agent1', launch='ccb-agent1-l1')
    record2 = _checkpoint_record(app, graph, 'agent2', launch='ccb-agent2-l1')
    path1 = _write_checkpoint(app, graph, 'agent1', record1)
    path2 = _write_checkpoint(app, graph, 'agent2', record2)
    bindings = {'agent1': _proven_binding(record1), 'agent2': _proven_binding(record2)}
    monkeypatch.setattr('ccbd.reload_runtime_move_checkpoint._binding', lambda source, name_: bindings[name_])
    monkeypatch.setattr('ccbd.reload_runtime_move.measure_moved_pane',
                        _measured_by_pane({'%1': ('main', '@main'), '%2': ('review', '@review')}))
    return app, graph, record1, record2, path1, path2


def _refuse_second_authorize(monkeypatch):
    import ccbd.reload_runtime_move as move_module
    from ccbd.services.dispatcher_runtime.residency_runtime.workers import Blocked

    real_authorize = move_module.authorize_moved_runtime_change

    def refuse_second(before, after, **kwargs):
        if kwargs['pane_id'] == '%2':
            raise Blocked('move_owner_changed')
        return real_authorize(before, after, **kwargs)

    monkeypatch.setattr(move_module, 'authorize_moved_runtime_change', refuse_second)


def test_move_preflight_refuses_a_foreign_record_before_any_mutation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from agents.store import AgentRuntimeStore
    from ccbd.reload_runtime_move import preflight_moved_workers, prepare_move_authority_journal

    app, graph, record1, _record2, _path1, path2 = _proven_move_fixture(
        tmp_path, monkeypatch, name='repo-move-preflight-foreign')
    record2 = _checkpoint_record(app, graph, 'agent2', launch='ccb-agent2-l1')
    foreign = dict(record2, binding=dict(record2['binding'], launch='ccb-agent2-earlier'))
    atomic_write_json(path2, foreign)
    layout = graph.runtime_service._layout
    before = AgentRuntimeStore(layout).load('agent2').to_record()

    journal = prepare_move_authority_journal(graph, graph, patch_result=_move_patch(
        moved={'agent2': '%2'}, windows={'agent2': 'review'}))
    blocked = journal.blocked_result()
    assert blocked is not None and blocked.status == 'blocked'
    assert blocked.diagnostics['reason'] == 'checkpoint_move_refused'
    assert blocked.diagnostics['message'] == 'checkpoint_owner_changed'
    assert journal.refusals['agent2']['state'] == 'checkpoint_owner_changed'
    one_shot = preflight_moved_workers(graph, graph, patch_result=_move_patch(
        moved={'agent2': '%2'}, windows={'agent2': 'review'}))
    assert one_shot is not None and one_shot.diagnostics['message'] == 'checkpoint_owner_changed'
    # The refusal itself mutated nothing, and the journal owns nothing to undo.
    assert json.loads(path2.read_text(encoding='utf-8')) == foreign
    assert AgentRuntimeStore(layout).load('agent2').to_record() == before
    report = journal.rollback()
    assert report['status'] == 'untouched' and report['complete'] is True and report['attempted'] is False


def test_move_preflight_admits_ordinary_panes_and_proven_workers(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from ccbd.reload_runtime_move import preflight_moved_workers

    app, graph, *_rest = _proven_move_fixture(tmp_path, monkeypatch, name='repo-move-preflight-admit')
    patch = _move_patch(moved={'agent1': '%1', 'agent2': '%2'},
                        windows={'agent1': 'main', 'agent2': 'review'})
    assert preflight_moved_workers(graph, graph, patch_result=patch) is None
    # An ordinary pane — no residency family selects it, no record exists — moves untouched.
    _ordinary_pane(monkeypatch)
    project_root = _project(tmp_path / 'repo-move-preflight-plain', BASE_CONFIG)
    plain_app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    plain_graph = _build_graph(plain_app, BASE_CONFIG, version=2)
    _seed_runtime(plain_graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(plain_graph.runtime_service, 'agent2', pane_id='%2')
    assert preflight_moved_workers(plain_graph, plain_graph, patch_result=_move_patch(
        moved={'agent2': '%2'}, windows={'agent2': 'review'})) is None


def test_move_preflight_refuses_an_unproven_selected_worker(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from ccbd.reload_runtime_move import prepare_move_authority_journal

    project_root = _project(tmp_path / 'repo-move-preflight-unproven', BASE_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, BASE_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    _select_worker_policy(monkeypatch)
    # The policy selects agent2, but its runtime cannot prove a supervisor binding.

    journal = prepare_move_authority_journal(graph, graph, patch_result=_move_patch(
        moved={'agent2': '%2'}, windows={'agent2': 'review'}))
    blocked = journal.blocked_result()
    assert blocked is not None
    assert blocked.diagnostics['message'] == 'runtime_unknown'
    assert journal.refusals['agent2']['state'] == 'binding_unproven'


def test_move_preflight_refuses_a_stranded_worker_record(tmp_path: Path, monkeypatch) -> None:
    from ccbd.reload_runtime_move import prepare_move_authority_journal

    project_root = _project(tmp_path / 'repo-move-preflight-stranded', BASE_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, BASE_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    record = _checkpoint_record(app, graph, 'agent2', launch='ccb-agent2-l1')
    path = _write_checkpoint(app, graph, 'agent2', record)
    # No residency family selects agent2, but its provider keeps wake-paired records:
    # moving the pane would strand this record above a newer authority epoch.
    _ordinary_pane(monkeypatch)

    journal = prepare_move_authority_journal(graph, graph, patch_result=_move_patch(
        moved={'agent2': '%2'}, windows={'agent2': 'review'}))
    blocked = journal.blocked_result()
    assert blocked is not None
    assert journal.refusals['agent2']['state'] == 'checkpoint_owner_unproven'
    assert json.loads(path.read_text(encoding='utf-8')) == record


def test_move_preflight_allows_an_inert_record_of_a_non_residency_provider(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from ccbd.reload_runtime_move import prepare_move_authority_journal
    from ccbd.services.dispatcher_runtime.residency_runtime import managed as m

    project_root = _project(tmp_path / 'repo-move-preflight-inert', BASE_CONFIG)
    app = CcbdApp(project_root, clock=lambda: NOW, pid=4242)
    graph = _build_graph(app, BASE_CONFIG, version=2)
    _seed_runtime(graph.runtime_service, 'agent1', pane_id='%1')
    _seed_runtime(graph.runtime_service, 'agent2', pane_id='%2')
    record = _checkpoint_record(app, graph, 'agent2', launch='ccb-agent2-l1')
    path = _write_checkpoint(app, graph, 'agent2', record)
    _ordinary_pane(monkeypatch)
    monkeypatch.setattr(m, 'supported', lambda provider: False)

    journal = prepare_move_authority_journal(graph, graph, patch_result=_move_patch(
        moved={'agent2': '%2'}, windows={'agent2': 'review'}))
    # The provider has no residency at all: the record can never be wake-compared,
    # so the pane moves as an ordinary pane and the record stays untouched.
    assert journal.blocked_result() is None
    assert json.loads(path.read_text(encoding='utf-8')) == record


def test_move_preflight_refuses_a_disagreeing_runtime_predecessor(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from ccbd.reload_runtime_move import prepare_move_authority_journal

    app, graph, *_rest = _proven_move_fixture(
        tmp_path, monkeypatch, name='repo-move-preflight-disagree')
    layout = graph.runtime_service._layout
    runtime_path = layout.agent_runtime_path('agent2')
    tampered = json.loads(runtime_path.read_text(encoding='utf-8'))
    tampered['binding_generation'] = 5
    atomic_write_json(runtime_path, tampered)

    journal = prepare_move_authority_journal(graph, graph, patch_result=_move_patch(
        moved={'agent2': '%2'}, windows={'agent2': 'review'}))
    blocked = journal.blocked_result()
    assert blocked is not None
    assert journal.refusals['agent2']['state'] == 'runtime_predecessor_disagrees'
    assert 'binding_generation' in journal.refusals['agent2']['fields']


def test_move_journal_compensates_owned_writes_only_when_asked(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from agents.store import AgentRuntimeStore
    from ccbd.reload_runtime_move import prepare_move_authority_journal, run_moved_agent_runtime_updates

    app, graph, record1, record2, path1, path2 = _proven_move_fixture(tmp_path, monkeypatch)
    _refuse_second_authorize(monkeypatch)
    layout = graph.runtime_service._layout
    before1 = AgentRuntimeStore(layout).load('agent1').to_record()
    before2 = AgentRuntimeStore(layout).load('agent2').to_record()

    journal = prepare_move_authority_journal(graph, graph, patch_result=_move_patch(
        moved={'agent1': '%1', 'agent2': '%2'}, windows={'agent1': 'main', 'agent2': 'review'}))
    result = run_moved_agent_runtime_updates(
        app, graph, patch_result=_move_patch(
            moved={'agent1': '%1', 'agent2': '%2'}, windows={'agent1': 'main', 'agent2': 'review'}),
        authority_journal=journal,
    )

    assert result.status == 'blocked'
    # Nothing self-compensated: both runtime writes and agent1's rebind stand on disk.
    moved1 = AgentRuntimeStore(layout).load('agent1')
    assert (moved1.tmux_window_name, moved1.binding_generation) == ('main', 2)
    moved2 = AgentRuntimeStore(layout).load('agent2')
    assert (moved2.tmux_window_name, moved2.binding_generation) == ('review', 2)
    assert json.loads(path1.read_text(encoding='utf-8'))['binding']['binding'] == 2
    assert json.loads(path2.read_text(encoding='utf-8'))['binding']['binding'] == 1

    report = journal.rollback()
    assert report['status'] == 'restored'
    assert report['complete'] is True and report['conflicts'] == [] and report['errors'] == []
    assert set(report['restored_agents']) == {'agent1', 'agent2'}
    assert json.loads(path1.read_text(encoding='utf-8')) == record1
    assert json.loads(path2.read_text(encoding='utf-8')) == record2
    assert AgentRuntimeStore(layout).load('agent1').to_record() == before1
    assert AgentRuntimeStore(layout).load('agent2').to_record() == before2
    # Idempotent: a second rollback still reports no conflict and changes nothing.
    again = journal.rollback()
    assert again['complete'] is True and again['conflicts'] == []
    assert AgentRuntimeStore(layout).load('agent1').to_record() == before1


def test_move_journal_preserves_a_concurrent_checkpoint_replacement(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from ccbd.reload_runtime_move import prepare_move_authority_journal, run_moved_agent_runtime_updates

    app, graph, record1, _record2, path1, _path2 = _proven_move_fixture(
        tmp_path, monkeypatch, name='repo-move-race-checkpoint')
    _refuse_second_authorize(monkeypatch)
    journal = prepare_move_authority_journal(graph, graph, patch_result=_move_patch(
        moved={'agent1': '%1', 'agent2': '%2'}, windows={'agent1': 'main', 'agent2': 'review'}))
    result = run_moved_agent_runtime_updates(
        app, graph, patch_result=_move_patch(
            moved={'agent1': '%1', 'agent2': '%2'}, windows={'agent1': 'main', 'agent2': 'review'}),
        authority_journal=journal,
    )
    assert result.status == 'blocked'
    # A concurrent wake replaced agent1's record after the rebind, before rollback.
    replacement = dict(record1, checkpoint=dict(session_id='replaced-by-wake', revision='r2'))
    atomic_write_json(path1, replacement)

    report = journal.rollback()
    assert report['status'] == 'conflict'
    assert report['complete'] is False
    assert 'checkpoint_restore_conflict:agent1' in report['conflicts']
    assert report['agents']['agent1']['checkpoint'] == 'conflict'
    assert report['agents']['agent1']['runtime'] == 'restored'
    assert 'agent1' not in report['restored_agents']
    # The replacement is preserved exactly: compensation never overwrites it.
    assert json.loads(path1.read_text(encoding='utf-8')) == replacement


def test_move_journal_preserves_a_concurrent_runtime_replacement(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from agents.store import AgentRuntimeStore
    from ccbd.reload_runtime_move import prepare_move_authority_journal, run_moved_agent_runtime_updates

    app, graph, *_rest = _proven_move_fixture(tmp_path, monkeypatch, name='repo-move-race-runtime')
    _refuse_second_authorize(monkeypatch)
    layout = graph.runtime_service._layout
    journal = prepare_move_authority_journal(graph, graph, patch_result=_move_patch(
        moved={'agent1': '%1', 'agent2': '%2'}, windows={'agent1': 'main', 'agent2': 'review'}))
    result = run_moved_agent_runtime_updates(
        app, graph, patch_result=_move_patch(
            moved={'agent1': '%1', 'agent2': '%2'}, windows={'agent1': 'main', 'agent2': 'review'}),
        authority_journal=journal,
    )
    assert result.status == 'blocked'
    # A concurrent writer advanced agent2's persisted record beyond this transaction.
    runtime_path = layout.agent_runtime_path('agent2')
    foreign = json.loads(runtime_path.read_text(encoding='utf-8'))
    foreign['restart_count'] = 7
    atomic_write_json(runtime_path, foreign)

    report = journal.rollback()
    assert report['status'] == 'conflict'
    assert 'runtime_restore_conflict:agent2' in report['conflicts']
    assert report['agents']['agent2']['runtime'] == 'conflict'
    assert AgentRuntimeStore(layout).load('agent2').restart_count == 7
    # agent1 was still this transaction's own: fully restored.
    assert report['agents']['agent1']['runtime'] == 'restored'


def test_move_compensation_leaves_a_concurrently_replaced_record_untouched(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import ccbd.reload_runtime_move as move_module
    from ccbd.reload_runtime_move import prepare_move_authority_journal, run_moved_agent_runtime_updates

    app, graph, record1, _record2, path1, _path2 = _proven_move_fixture(
        tmp_path, monkeypatch, name='repo-move-race-rebind')
    real_rebind = move_module.rebind_moved_checkpoint

    def racing_rebind(transition, **kwargs):
        if transition.agent_name == 'agent1':
            # A concurrent wake rewrote the record between capture and rebind.
            atomic_write_json(transition.path,
                              dict(record1, checkpoint=dict(session_id='moved-on', revision='r3')))
        return real_rebind(transition, **kwargs)

    monkeypatch.setattr(move_module, 'rebind_moved_checkpoint', racing_rebind)
    journal = prepare_move_authority_journal(graph, graph, patch_result=_move_patch(
        moved={'agent1': '%1', 'agent2': '%2'}, windows={'agent1': 'main', 'agent2': 'review'}))
    result = run_moved_agent_runtime_updates(
        app, graph, patch_result=_move_patch(
            moved={'agent1': '%1', 'agent2': '%2'}, windows={'agent1': 'main', 'agent2': 'review'}),
        authority_journal=journal,
    )

    assert result.status == 'blocked'
    assert result.diagnostics['message'] == 'checkpoint_owner_changed'
    # The rebind refused before it owned anything, so compensation has no write to
    # undo here and the replacement survives untouched.
    assert json.loads(path1.read_text(encoding='utf-8'))['checkpoint'] == {
        'session_id': 'moved-on', 'revision': 'r3'}
    report = journal.rollback()
    assert 'checkpoint_restore_conflict:agent1' not in report['conflicts']
    assert 'checkpoint' not in report['agents']['agent1']
    assert json.loads(path1.read_text(encoding='utf-8'))['checkpoint'] == {
        'session_id': 'moved-on', 'revision': 'r3'}


def test_move_journal_commit_confirms_ownership_without_undo(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from agents.store import AgentRuntimeStore
    from ccbd.reload_runtime_move import prepare_move_authority_journal, run_moved_agent_runtime_updates

    app, graph, _record1, _record2, path1, path2 = _proven_move_fixture(
        tmp_path, monkeypatch, name='repo-move-commit')
    layout = graph.runtime_service._layout
    journal = prepare_move_authority_journal(graph, graph, patch_result=_move_patch(
        moved={'agent1': '%1', 'agent2': '%2'}, windows={'agent1': 'main', 'agent2': 'review'}))
    result = run_moved_agent_runtime_updates(
        app, graph, patch_result=_move_patch(
            moved={'agent1': '%1', 'agent2': '%2'}, windows={'agent1': 'main', 'agent2': 'review'}),
        authority_journal=journal,
    )
    assert result.status == 'moved'

    report = journal.commit()
    assert report['status'] == 'committed'
    assert report['complete'] is True and report['conflicts'] == []
    assert set(report['restored_agents']) == {'agent1', 'agent2'}
    # Commit never undoes: both successors stand.
    assert AgentRuntimeStore(layout).load('agent2').binding_generation == 2
    assert json.loads(path2.read_text(encoding='utf-8'))['binding']['binding'] == 2
    assert json.loads(path1.read_text(encoding='utf-8'))['binding']['binding'] == 2


def test_move_refuses_when_the_destination_id_disagrees_with_the_plan(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from ccbd.reload_runtime_move import run_moved_agent_runtime_updates

    app, graph, record1, _record2, _path1, path2 = _proven_move_fixture(
        tmp_path, monkeypatch, name='repo-move-dest-id')
    plan = _move_patch(moved={'agent2': '%2'}, windows={'agent2': 'review'},
                       window_ids={'agent2': '@elsewhere'})
    result = run_moved_agent_runtime_updates(app, graph, patch_result=plan)
    assert result.status == 'blocked'
    assert result.diagnostics['message'] == 'move_destination_mismatch'
    assert json.loads(path2.read_text(encoding='utf-8'))['binding']['binding'] == 1

    plan = _move_patch(moved={'agent2': '%2'}, windows={'agent2': 'review'},
                       window_ids={'agent2': '@review'})
    result = run_moved_agent_runtime_updates(app, graph, patch_result=plan)
    assert result.status == 'moved'
    moved = graph.registry.get('agent2')
    assert (moved.tmux_window_name, moved.tmux_window_id) == ('review', '@review')


def test_restore_helpers_compare_persistence_level_records(tmp_path: Path) -> None:
    from ccbd.reload_runtime_move import restore_moved_runtime_record
    from ccbd.reload_runtime_move_checkpoint import (
        MovedCheckpointTransition,
        expected_moved_successor,
        restore_moved_checkpoint,
    )

    layout = PathLayout(tmp_path / 'repo-restore-helpers')
    saved = dict(binding={'launch': 'l1', 'pane': '%1', 'socket': '/run/tmux.sock',
                          'binding': 1, 'runtime': 1},
                 phase='hibernated', checkpoint=dict(session_id='native'), previous=None)
    path = layout.agent_dir('claude') / 'hibernation.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, saved)
    transition = MovedCheckpointTransition(agent_name='claude', path=path, saved=saved,
                                           identity=dict(saved['binding']))
    successor = expected_moved_successor(saved)
    assert successor['binding']['binding'] == 2 and successor['binding']['runtime'] == 2
    assert successor['phase'] == saved['phase'] and successor['checkpoint'] == saved['checkpoint']

    # Nothing written yet: nothing to restore.
    assert restore_moved_checkpoint(transition) == 'unchanged'
    # The exact transaction successor is undone; a second pass sees the predecessor.
    atomic_write_json(path, successor)
    assert restore_moved_checkpoint(transition) == 'restored'
    assert json.loads(path.read_text(encoding='utf-8')) == saved
    assert restore_moved_checkpoint(transition) == 'unchanged'
    # A concurrent replacement is preserved and reported.
    atomic_write_json(path, dict(saved, previous='someone-else'))
    assert restore_moved_checkpoint(transition) == 'conflict'
    assert json.loads(path.read_text(encoding='utf-8'))['previous'] == 'someone-else'
    path.unlink()
    assert restore_moved_checkpoint(transition) == 'missing'

    runtime_path = layout.agent_runtime_path('claude')
    predecessor = {'schema_version': 2, 'record_type': 'agent_runtime', 'agent_name': 'claude',
                   'binding_generation': 1, 'runtime_generation': 1}
    successor_record = dict(predecessor, binding_generation=2, runtime_generation=2)
    assert restore_moved_runtime_record(layout, 'claude', None) == 'unchanged'
    assert restore_moved_runtime_record(layout, 'claude', None, expected=(successor_record,)) == 'unchanged'
    atomic_write_json(runtime_path, successor_record)
    assert restore_moved_runtime_record(layout, 'claude', predecessor,
                                        expected=(successor_record,)) == 'restored'
    assert json.loads(runtime_path.read_text(encoding='utf-8')) == predecessor
    assert restore_moved_runtime_record(layout, 'claude', predecessor) == 'unchanged'
    # A field the dataclass compares unequal-free still shows at the record level:
    # an idle timestamp a concurrent writer left is a replacement, not our successor.
    atomic_write_json(runtime_path, dict(successor_record, dispatch_idle_since='2026-05-29T00:01:00Z'))
    assert restore_moved_runtime_record(layout, 'claude', predecessor,
                                        expected=(successor_record,)) == 'conflict'
    assert json.loads(runtime_path.read_text(encoding='utf-8'))['dispatch_idle_since'] == '2026-05-29T00:01:00Z'
    assert restore_moved_runtime_record(layout, 'claude', None, expected=(successor_record,)) == 'conflict'


def test_checkpoint_guard_serializes_the_shared_record_lock(tmp_path: Path) -> None:
    import threading
    from storage.locks import file_lock

    from ccbd.reload_runtime_move_checkpoint import (
        MovedCheckpointTransition,
        rebind_moved_checkpoint,
    )
    from ccbd.services.dispatcher_runtime.residency_runtime.workers import checkpoint_guard_path

    layout = PathLayout(tmp_path / 'repo-guard')
    path = layout.agent_dir('claude') / 'hibernation.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    saved = dict(binding={'launch': 'l1', 'pane': '%1', 'socket': '/run/tmux.sock',
                          'binding': 1, 'runtime': 1},
                 phase='hibernated', checkpoint=dict(session_id='native'), previous=None)
    atomic_write_json(path, saved)
    assert checkpoint_guard_path(path) == path.parent / 'hibernation.json.lock'
    transition = MovedCheckpointTransition(agent_name='claude', path=path, saved=saved,
                                           identity=dict(saved['binding']))

    guard = checkpoint_guard_path(path)
    with file_lock(guard):
        # Another writer holds the guard: the rebind waits for it instead of
        # interleaving its read-compare-write, then completes normally.
        done = threading.Event()

        def rebind():
            rebind_moved_checkpoint(transition, binding_generation=2, runtime_generation=2,
                                    pane_id='%1', socket_path='/run/tmux.sock')
            done.set()

        worker = threading.Thread(target=rebind, daemon=True)
        worker.start()
        worker.join(timeout=0.3)
        assert not done.is_set()
    worker.join(timeout=5)
    assert done.is_set() and not worker.is_alive()
    rebased = json.loads(path.read_text(encoding='utf-8'))
    assert rebased['binding']['binding'] == 2 and rebased['binding']['runtime'] == 2
