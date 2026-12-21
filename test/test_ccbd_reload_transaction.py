from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agents.config_loader import load_project_config
from ccbd.app import CcbdApp
from ccbd.app_runtime.service_graph import CcbdServiceGraphDependencies, build_ccbd_service_graph
from ccbd.lifecycle_report_store import CcbdShutdownReportStore, CcbdStartupReportStore
from ccbd.metrics import ControlPlaneMetrics
from ccbd.project_view import ProjectViewStateStore
from ccbd.reload_runtime_mount import AdditiveRuntimeMountResult
from ccbd.reload_transaction import publish_additive_reload_transaction
from ccbd.services import CcbdLifecycleStore, MountManager, OwnershipGuard, SnapshotWriter
from ccbd.services.lifecycle import build_lifecycle
from ccbd.services.project_namespace import ProjectNamespaceController
from ccbd.services.project_namespace_runtime import NamespacePatchApplyResult
from ccbd.services.project_namespace_state import ProjectNamespaceState, ProjectNamespaceStateStore
from ccbd.services.start_policy import CcbdStartPolicyStore
from fault_injection import FaultInjectionService
from ccbd.reload_move_recovery import MoveRecoveryStore, begin_move_recovery_intent
from ccbd.reload_move_transaction import MoveTransaction
from provider_core.catalog import build_default_provider_catalog
from provider_execution.registry import build_default_execution_registry
from provider_execution.service import ExecutionService
from provider_execution.state_store import ExecutionStateStore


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

NOW = '2026-05-29T00:00:00Z'


def test_reload_transaction_updates_signatures_then_publishes_graph(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-publish-success', BASE_CONFIG)
    old_graph = app.service_graph
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    namespace = _namespace(app)

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=namespace,
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
    )

    assert result.status == 'published'
    assert result.old_graph_version == 1
    assert result.published_graph_version == 2
    assert result.old_config_signature == old_graph.config_identity['config_signature']
    assert result.new_config_signature == new_graph.config_identity['config_signature']
    assert app.service_graph is new_graph
    assert app.config is new_graph.config
    assert app.config_identity == new_graph.config_identity
    assert app.registry is new_graph.registry
    assert app.control_plane_metrics.service_graph_version == 2
    lease = app.mount_manager.load_state()
    lifecycle = app.lifecycle_store.load()
    assert lease.config_signature == new_graph.config_identity['config_signature']
    assert app.lease.config_signature == new_graph.config_identity['config_signature']
    assert lifecycle.config_signature == new_graph.config_identity['config_signature']
    assert lifecycle.namespace_epoch == namespace.namespace_epoch
    assert result.diagnostics['graph_published'] is True
    assert result.diagnostics['lease_or_lifecycle_written'] is True
    assert result.diagnostics['config_watch_started'] is False
    assert result.diagnostics['unload_or_replace_executed'] is False
    handoff = result.diagnostics['namespace_signature_handoff']
    assert handoff['attempted'] is True
    assert handoff['written'] is True
    assert handoff['complete'] is True
    assert handoff['previous_signature'] == old_graph.config.topology_signature
    assert handoff['target_signature'] == new_graph.config.topology_signature
    assert ProjectNamespaceStateStore(app.paths).load().layout_signature == new_graph.config.topology_signature


def test_reload_transaction_handoff_changes_only_the_layout_signature(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-handoff-full-record', BASE_CONFIG)
    old_graph = app.service_graph
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    namespace = _namespace(app)
    before = ProjectNamespaceStateStore(app.paths).load().to_record()

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=namespace,
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
    )

    assert result.status == 'published'
    after = ProjectNamespaceStateStore(app.paths).load().to_record()
    assert after.pop('layout_signature') == new_graph.config.topology_signature
    assert before.pop('layout_signature') == old_graph.config.topology_signature
    assert after == before


def test_reload_transaction_handoff_is_idempotent_when_already_target(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-handoff-idempotent', BASE_CONFIG)
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    target_signature = new_graph.config.topology_signature
    namespace = _namespace(app)
    state_store = ProjectNamespaceStateStore(app.paths)
    seeded = state_store.load()
    state_store.save(
        ProjectNamespaceState.from_record({**seeded.to_record(), 'layout_signature': target_signature})
    )
    before = state_store.load().to_record()

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=namespace,
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
    )

    assert result.status == 'published'
    handoff = result.diagnostics['namespace_signature_handoff']
    assert handoff['attempted'] is True
    assert handoff['written'] is False
    assert handoff['idempotent'] is True
    assert handoff['complete'] is True
    assert state_store.load().to_record() == before


def test_reload_transaction_refuses_unrelated_namespace_signature(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-handoff-unrelated', BASE_CONFIG)
    old_graph = app.service_graph
    old_lease = app.mount_manager.load_state().to_record()
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    namespace = _namespace(app)
    state_store = ProjectNamespaceStateStore(app.paths)
    seeded = state_store.load()
    state_store.save(
        ProjectNamespaceState.from_record({**seeded.to_record(), 'layout_signature': 'an-unrelated-signature'})
    )

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=namespace,
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'namespace_signature_handoff_failed'
    assert 'namespace_signature_unrelated' in result.diagnostics['error']
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False
    assert app.service_graph is old_graph
    assert app.mount_manager.load_state().to_record() == old_lease
    # An unrelated persisted signature is not authorization to overwrite it.
    assert state_store.load().layout_signature == 'an-unrelated-signature'
    handoff = result.diagnostics['namespace_signature_handoff']
    assert handoff['written'] is False
    assert handoff['reason'] == 'namespace_signature_unrelated'


def test_reload_transaction_refuses_changed_namespace_epoch(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-handoff-foreign-epoch', BASE_CONFIG)
    old_graph = app.service_graph
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    namespace = _namespace(app)
    state_store = ProjectNamespaceStateStore(app.paths)
    seeded = state_store.load()
    state_store.save(
        ProjectNamespaceState.from_record({**seeded.to_record(), 'namespace_epoch': seeded.namespace_epoch + 1})
    )

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=namespace,
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'namespace_signature_handoff_failed'
    assert 'namespace_identity_changed' in result.diagnostics['error']
    assert app.service_graph is old_graph
    assert state_store.load().namespace_epoch == seeded.namespace_epoch + 1
    assert state_store.load().layout_signature == old_graph.config.topology_signature
    handoff = result.diagnostics['namespace_signature_handoff']
    assert handoff['reason'] == 'namespace_identity_changed'
    assert handoff['written'] is False


def test_reload_transaction_namespace_write_failure_compensates_signatures(tmp_path, monkeypatch) -> None:
    app = _started_app(tmp_path / 'repo-handoff-write-fail', BASE_CONFIG)
    old_graph = app.service_graph
    old_signature = old_graph.config_identity['config_signature']
    old_topology_signature = old_graph.config.topology_signature
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    namespace = _namespace(app)
    state_store = ProjectNamespaceStateStore(app.paths)
    monkeypatch.setattr(
        app.project_namespace._state_store,
        'save',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError('namespace state store unavailable')),
    )

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=namespace,
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'namespace_signature_handoff_failed'
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False
    assert result.diagnostics['signature_rollback']['attempted'] is True
    assert result.diagnostics['signature_rollback']['complete'] is True
    assert app.service_graph is old_graph
    assert app.mount_manager.load_state().config_signature == old_signature
    assert app.lifecycle_store.load().config_signature == old_signature
    persisted = state_store.load()
    assert persisted.layout_signature == old_topology_signature
    handoff = result.diagnostics['namespace_signature_handoff']
    assert handoff['written'] is False
    assert handoff['reason'] == 'namespace_signature_write_failed'
    assert handoff['predecessor']['layout_signature'] == old_topology_signature


def test_reload_transaction_exception_after_replacement_keeps_target_signature(tmp_path, monkeypatch) -> None:
    app = _started_app(tmp_path / 'repo-handoff-late-exception', BASE_CONFIG)
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    namespace = _namespace(app)
    state_store = ProjectNamespaceStateStore(app.paths)
    real_save = state_store.save

    def _save_then_raise(state):
        real_save(state)
        raise RuntimeError('observer close failed after the atomic replacement')

    monkeypatch.setattr(app.project_namespace._state_store, 'save', _save_then_raise)

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=namespace,
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
    )

    # An exception after the atomic replacement does not prove the write failed.
    assert result.status == 'published'
    handoff = result.diagnostics['namespace_signature_handoff']
    assert handoff['written'] is True
    assert handoff['complete'] is True
    assert handoff['error_type'] == 'RuntimeError'
    assert state_store.load().layout_signature == new_graph.config.topology_signature


def test_reload_transaction_publishes_runtime_move_result(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-publish-move-success', BASE_CONFIG)
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=_namespace(app),
        namespace_patch_result=NamespacePatchApplyResult(
            status='applied',
            moved_agents={'agent2': '%2'},
            moved_agent_windows={'agent2': 'review'},
            preserved_before={'agent1': '%1', 'agent2': '%2'},
            preserved_after={'agent1': '%1', 'agent2': '%2'},
        ),
        runtime_mount_result=AdditiveRuntimeMountResult(
            status='moved',
            requested_agents=('agent2',),
            moved_agents=('agent2',),
            runtime_authority_moved_agents=('agent2',),
            preserved_runtime_unchanged_agents=('agent1',),
            diagnostics={
                'graph_published': False,
                'lease_or_lifecycle_written': False,
            },
        ),
    )

    assert result.status == 'published'
    assert result.runtime_mount['status'] == 'moved'
    assert result.runtime_mount['runtime_authority_moved_agents'] == ['agent2']
    assert app.service_graph is new_graph


def test_reload_transaction_blocks_namespace_patch_failure_without_publish(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-namespace-fail', BASE_CONFIG)
    old_graph = app.service_graph
    old_lease = app.mount_manager.load_state().to_record()
    old_lifecycle = app.lifecycle_store.load().to_record()
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=_namespace(app),
        namespace_patch_result=NamespacePatchApplyResult(
            status='failed',
            diagnostics={'reason': 'namespace_patch_failed'},
        ),
        runtime_mount_result=_runtime_mount_result(),
    )

    assert result.status == 'blocked'
    assert result.diagnostics['reason'] == 'namespace_patch_not_applied'
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False
    assert app.service_graph is old_graph
    assert app.config_identity == old_graph.config_identity
    assert app.mount_manager.load_state().to_record() == old_lease
    assert app.lifecycle_store.load().to_record() == old_lifecycle


def test_reload_transaction_blocks_runtime_mount_failure_without_publish(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-runtime-fail', BASE_CONFIG)
    old_graph = app.service_graph
    old_lease = app.mount_manager.load_state().to_record()
    old_lifecycle = app.lifecycle_store.load().to_record()
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=_namespace(app),
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=AdditiveRuntimeMountResult(
            status='failed',
            requested_agents=('agent3',),
            runtime_authority_written_agents=('agent3',),
            partial=True,
            diagnostics={
                'reason': 'runtime_mount_failed',
                'graph_published': False,
                'lease_or_lifecycle_written': False,
            },
        ),
    )

    assert result.status == 'blocked'
    assert result.diagnostics['reason'] == 'runtime_mount_not_ready'
    assert result.runtime_mount['partial'] is True
    assert result.runtime_mount['runtime_authority_written_agents'] == ['agent3']
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False
    assert app.service_graph is old_graph
    assert app.mount_manager.load_state().to_record() == old_lease
    assert app.lifecycle_store.load().to_record() == old_lifecycle


def test_reload_transaction_signature_failure_does_not_publish_graph(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-signature-fail', BASE_CONFIG)
    old_graph = app.service_graph
    old_lifecycle = app.lifecycle_store.load().to_record()
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    app.lifecycle_store.save(app.lifecycle_store.load().with_updates(owner_daemon_instance_id='other-daemon'))

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=_namespace(app),
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'signature_handoff_failed'
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False
    assert app.service_graph is old_graph
    assert app.config_identity == old_graph.config_identity
    assert app.mount_manager.load_state().config_signature == old_graph.config_identity['config_signature']
    assert app.lifecycle_store.load().config_signature == old_lifecycle['config_signature']


def test_reload_transaction_lifecycle_write_failure_rolls_back_lease_signature(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-lifecycle-write-fail', BASE_CONFIG)
    old_graph = app.service_graph
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=_namespace(app),
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
        update_lifecycle_config_signature_fn=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError('lifecycle write failed')
        ),
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'signature_handoff_failed'
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False
    assert result.diagnostics['signature_rollback']['attempted'] is True
    assert result.diagnostics['signature_rollback']['complete'] is True
    assert result.lease['config_signature'] == old_graph.config_identity['config_signature']
    assert result.lifecycle['config_signature'] == old_graph.config_identity['config_signature']
    assert app.service_graph is old_graph
    assert app.config_identity == old_graph.config_identity
    assert app.mount_manager.load_state().config_signature == old_graph.config_identity['config_signature']
    assert app.lifecycle_store.load().config_signature == old_graph.config_identity['config_signature']


def test_reload_transaction_stale_lease_generation_blocks_before_publish(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-stale-lease', BASE_CONFIG)
    old_graph = app.service_graph
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    app.mount_manager.mark_mounted(
        project_id=app.project_id,
        pid=app.pid,
        socket_path=app.paths.ccbd_socket_path,
        generation=2,
        config_signature=old_graph.config_identity['config_signature'],
        daemon_instance_id=app.daemon_instance_id,
    )

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=_namespace(app),
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'signature_handoff_failed'
    assert 'generation changed' in result.diagnostics['error']
    assert result.diagnostics['graph_published'] is False
    assert app.service_graph is old_graph
    assert app.mount_manager.load_state().config_signature == old_graph.config_identity['config_signature']


def test_reload_transaction_publish_failure_rolls_back_signatures_and_keeps_app_graph_old(
    tmp_path: Path,
) -> None:
    app = _started_app(tmp_path / 'repo-publish-fail', BASE_CONFIG)
    old_graph = app.service_graph
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=_namespace(app),
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
        publish_graph_fn=lambda _graph: (_ for _ in ()).throw(RuntimeError('publish failed')),
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'service_graph_publish_failed'
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is False
    assert result.diagnostics['signature_rollback']['attempted'] is True
    assert result.diagnostics['signature_rollback']['complete'] is True
    assert app.service_graph is old_graph
    assert app.config_identity == old_graph.config_identity
    assert app.mount_manager.load_state().config_signature == old_graph.config_identity['config_signature']
    assert app.lifecycle_store.load().config_signature == old_graph.config_identity['config_signature']


def test_project_reload_non_dry_run_no_change_noops_after_publish_transaction_helper(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-block-no-change', BASE_CONFIG)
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


def _started_app(project_root: Path, config_text: str) -> CcbdApp:
    app = CcbdApp(_project(project_root, config_text), clock=lambda: NOW, pid=4242)
    _store_namespace(app)
    app.lease = app.mount_manager.mark_mounted(
        project_id=app.project_id,
        pid=app.pid,
        socket_path=app.paths.ccbd_socket_path,
        generation=1,
        started_at=NOW,
        config_signature=app.config_identity['config_signature'],
        keeper_pid=app.keeper_pid,
        daemon_instance_id=app.daemon_instance_id,
    )
    app.lifecycle_store.save(
        build_lifecycle(
            project_id=app.project_id,
            occurred_at=NOW,
            desired_state='running',
            phase='mounted',
            generation=1,
            keeper_pid=app.keeper_pid,
            owner_pid=app.pid,
            owner_daemon_instance_id=app.daemon_instance_id,
            config_signature=app.config_identity['config_signature'],
            socket_path=app.paths.ccbd_socket_path,
            namespace_epoch=3,
        )
    )
    return app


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
            start_policy_store=CcbdStartPolicyStore(app.paths),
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
            daemon_generation_getter=lambda: app.lease.generation if app.lease is not None else None,
            mount_missing_runtime_fn=lambda _agent_name: False,
            supervision_suspended_fn=lambda: False,
            version=version,
        )
    )


def _namespace_patch_result() -> NamespacePatchApplyResult:
    return NamespacePatchApplyResult(
        status='applied',
        agent_panes={'agent3': '%3'},
        preserved_before={'agent1': '%1', 'agent2': '%2'},
        preserved_after={'agent1': '%1', 'agent2': '%2'},
        diagnostics={
            'graph_published': False,
            'runtime_authority_written': False,
            'lease_or_lifecycle_written': False,
        },
    )


def _runtime_mount_result() -> AdditiveRuntimeMountResult:
    return AdditiveRuntimeMountResult(
        status='mounted',
        requested_agents=('agent3',),
        mounted_agents=('agent3',),
        runtime_authority_written_agents=('agent3',),
        preserved_runtime_unchanged_agents=('agent1', 'agent2'),
        diagnostics={
            'graph_published': False,
            'lease_or_lifecycle_written': False,
        },
    )


def _store_namespace(app: CcbdApp) -> ProjectNamespaceState:
    """Persist a realistic pre-reload namespace record for the old topology.

    Structural handoff tests start from the state a topology-managed daemon
    actually persists: the namespace created by the current graph's topology,
    carrying that topology's layout signature.
    """
    state = ProjectNamespaceState(
        project_id=app.project_id,
        namespace_epoch=3,
        tmux_socket_path=str(app.paths.ccbd_tmux_socket_path),
        tmux_session_name=app.paths.ccbd_tmux_session_name,
        layout_version=3,
        layout_signature=app.config.topology_signature,
        control_window_name=app.paths.ccbd_tmux_control_window_name,
        control_window_id='@control',
        workspace_window_name='main',
        workspace_window_id='@main',
        workspace_epoch=1,
        ui_attachable=True,
        last_started_at=NOW,
    )
    ProjectNamespaceStateStore(app.paths).save(state)
    return state


def _namespace(app: CcbdApp):
    state = _store_namespace(app)
    return SimpleNamespace(
        project_id=state.project_id,
        namespace_epoch=state.namespace_epoch,
        tmux_socket_path=state.tmux_socket_path,
        tmux_session_name=state.tmux_session_name,
        layout_version=state.layout_version,
        layout_signature=state.layout_signature,
        namespace_backend_family=state.namespace_backend_family,
        backend_impl=state.backend_impl,
        namespace_id=state.namespace_id,
        namespace_session_name=state.namespace_session_name,
        namespace_ipc_kind=state.namespace_ipc_kind,
        namespace_ipc_ref=state.namespace_ipc_ref,
        namespace_restore_token=state.namespace_restore_token,
        control_window_name=state.control_window_name,
        control_window_id=state.control_window_id,
        workspace_window_name=state.workspace_window_name,
        workspace_window_id=state.workspace_window_id,
        workspace_epoch=state.workspace_epoch,
        ui_attachable=state.ui_attachable,
    )


class _RecordingJournal:
    def __init__(self, *, rollback_summary=None, commit_summary=None) -> None:
        self.rollbacks = 0
        self.commits = 0
        self._rollback = dict(
            rollback_summary
            or {
                'attempted': True,
                'complete': True,
                'actions': [],
                'conflicts': [],
                'errors': [],
                'restored_agents': ['agent2'],
                'agents': {'agent2': {'runtime': 'restored', 'checkpoint': 'restored'}},
                'status': 'restored',
            }
        )
        self._commit = dict(
            commit_summary
            or {
                'attempted': True,
                'complete': True,
                'actions': [],
                'conflicts': [],
                'errors': [],
                'restored_agents': ['agent2'],
                'agents': {'agent2': {'runtime': 'confirmed', 'checkpoint': 'confirmed'}},
                'status': 'committed',
            }
        )

    def blocked_result(self):
        return None

    def rollback(self) -> dict[str, object]:
        self.rollbacks += 1
        return dict(self._rollback)

    def commit(self) -> dict[str, object]:
        self.commits += 1
        return dict(self._commit)


def _move_transaction(app: CcbdApp, old_graph, new_graph, *, pane, authority, marker=None):
    return MoveTransaction(
        app,
        old_graph=old_graph,
        target_graph=new_graph,
        plan={},
        namespace=_namespace(app),
        pane_journal=pane,
        authority_journal=authority,
        marker=marker,
    )


def test_publish_exception_after_swap_finishes_committed_without_undo(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-commit-exception', BASE_CONFIG)
    old_graph = app.service_graph
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)

    def swap_then_raise(graph):
        app.publish_service_graph(graph)
        raise RuntimeError('residency coordinator close failed')

    pane = _RecordingJournal()
    authority = _RecordingJournal()
    transaction = _move_transaction(
        app,
        old_graph,
        new_graph,
        pane=pane,
        authority=authority,
        marker=begin_move_recovery_intent(
            app,
            old_config_signature='old-signature',
            target_config_signature='new-signature',
            stage='runtime_updated',
        ),
    )

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=_namespace(app),
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
        publish_graph_fn=swap_then_raise,
        move_transaction=transaction,
    )

    assert result.status == 'published'
    assert result.published_graph_version == 2
    assert result.diagnostics['graph_published'] is True
    assert result.diagnostics['publish_commit_exception']['error_type'] == 'RuntimeError'
    assert result.diagnostics['move_recovery']['commit'] == 'published'
    assert pane.rollbacks == 0 and authority.rollbacks == 0
    assert pane.commits == 1 and authority.commits == 1
    assert app.service_graph is new_graph
    assert app.mount_manager.load_state().config_signature == new_graph.config_identity['config_signature']
    # Committed: the namespace signature handoff stays at the target topology.
    assert ProjectNamespaceStateStore(app.paths).load().layout_signature == new_graph.config.topology_signature
    assert not app.paths.ccbd_move_recovery_path.exists()


def test_publication_unresolved_fences_and_never_rolls_back(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-unresolved-publish', BASE_CONFIG)
    old_graph = app.service_graph
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    new_signature = new_graph.config_identity['config_signature']
    third_graph = _build_graph(app, ADD_AGENT_CONFIG, version=3)

    def swap_to_third_then_raise(graph):
        app.publish_service_graph(third_graph)
        raise RuntimeError('unknown publication state')

    pane = _RecordingJournal()
    authority = _RecordingJournal()
    transaction = _move_transaction(
        app,
        old_graph,
        new_graph,
        pane=pane,
        authority=authority,
        marker=begin_move_recovery_intent(
            app,
            old_config_signature='old-signature',
            target_config_signature='new-signature',
            stage='runtime_updated',
        ),
    )

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=_namespace(app),
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
        publish_graph_fn=swap_to_third_then_raise,
        move_transaction=transaction,
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'publication_unresolved'
    assert result.diagnostics['publish_outcome'] == 'unresolved'
    assert result.diagnostics['move_recovery']['recovery_required'] is True
    assert result.diagnostics['lease_or_lifecycle_written'] is True
    # Nothing may be speculatively undone: the graph may actually be committed.
    assert pane.rollbacks == 0 and authority.rollbacks == 0
    assert app.mount_manager.load_state().config_signature == new_signature
    assert app.lifecycle_store.load().config_signature == new_signature
    # Unresolved: no speculative namespace restoration either; the handoff
    # already advanced the persisted signature before the swap attempt.
    assert ProjectNamespaceStateStore(app.paths).load().layout_signature == new_graph.config.topology_signature
    marker = MoveRecoveryStore(app.paths).load()
    assert marker is not None
    assert marker.recovery_required is True
    assert marker.reason == 'publication_unresolved'


def test_publish_failure_before_swap_rolls_back_signatures_and_journals(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-move-publish-fail', BASE_CONFIG)
    old_graph = app.service_graph
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    old_signature = old_graph.config_identity['config_signature']
    pane = _RecordingJournal()
    authority = _RecordingJournal()
    transaction = _move_transaction(app, old_graph, new_graph, pane=pane, authority=authority)

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=_namespace(app),
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
        publish_graph_fn=lambda _graph: (_ for _ in ()).throw(RuntimeError('publish failed')),
        move_transaction=transaction,
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'service_graph_publish_failed'
    assert result.diagnostics['signature_rollback']['complete'] is True
    assert result.diagnostics['signature_rollback']['namespace']['state'] == 'restored'
    # Unpublished: the exact namespace predecessor is restored alongside the
    # lease and lifecycle signature rollback.
    assert ProjectNamespaceStateStore(app.paths).load().layout_signature == old_graph.config.topology_signature
    move_recovery = result.diagnostics['move_recovery']
    assert move_recovery['attempted'] is True
    assert move_recovery['complete'] is True
    assert move_recovery['signatures'] == 'restored'
    assert move_recovery['physical'] == 'restored'
    assert move_recovery['runtime'] == 'restored'
    assert move_recovery['signatures'] == 'restored'
    assert pane.rollbacks == 1 and authority.rollbacks == 1
    assert pane.commits == 0 and authority.commits == 0
    assert app.service_graph is old_graph
    assert app.mount_manager.load_state().config_signature == old_signature
    assert not app.paths.ccbd_move_recovery_path.exists()


def test_namespace_rollback_conflict_preserves_newer_state_and_fences(tmp_path: Path) -> None:
    app = _started_app(tmp_path / 'repo-handoff-conflict', BASE_CONFIG)
    old_graph = app.service_graph
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    pane = _RecordingJournal()
    authority = _RecordingJournal()
    transaction = _move_transaction(app, old_graph, new_graph, pane=pane, authority=authority)
    state_store = ProjectNamespaceStateStore(app.paths)
    seeded_epoch = state_store.load().namespace_epoch

    def publish_after_foreign_namespace_write(graph):
        # A concurrent writer replaced the namespace record after the handoff:
        # the rollback must preserve the newer state, never blindly overwrite.
        persisted = state_store.load()
        state_store.save(
            ProjectNamespaceState.from_record({**persisted.to_record(), 'namespace_epoch': persisted.namespace_epoch + 1})
        )
        raise RuntimeError('publish failed')

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=_namespace(app),
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
        publish_graph_fn=publish_after_foreign_namespace_write,
        move_transaction=transaction,
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'service_graph_publish_failed'
    rollback = result.diagnostics['signature_rollback']
    assert rollback['attempted'] is True
    assert rollback['complete'] is False
    assert rollback['namespace']['complete'] is False
    assert rollback['namespace']['state'] == 'conflict'
    # The newer/unknown namespace state is preserved, not overwritten.
    assert state_store.load().namespace_epoch == seeded_epoch + 1
    move_recovery = result.diagnostics['move_recovery']
    assert move_recovery['complete'] is False
    assert move_recovery['signatures'] == 'partial'
    assert move_recovery['recovery_required'] is True
    assert MoveRecoveryStore(app.paths).load() is not None
    assert MoveRecoveryStore(app.paths).load().recovery_required is True


def test_reload_transaction_unverified_namespace_write_fences_publication(tmp_path, monkeypatch) -> None:
    """A write that cannot be verified still participates in the rollback.

    The save may have landed before the read failed: the attempted handoff is
    retained in the rollback, the restore classifies by the persisted record,
    and the ambiguous non-move failure is fenced via the existing publication
    fence instead of silently reporting a complete compensation.
    """
    app = _started_app(tmp_path / 'repo-handoff-unverified', BASE_CONFIG)
    old_graph = app.service_graph
    old_signature = old_graph.config_identity['config_signature']
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    namespace = _namespace(app)
    state_store = ProjectNamespaceStateStore(app.paths)
    real_load = state_store.load
    loads = {'n': 0}

    def _unreadable_after_save():
        loads['n'] += 1
        if loads['n'] >= 3:  # ready + compare succeed, the post-save verify fails
            raise RuntimeError('namespace state unreadable')
        return real_load()

    monkeypatch.setattr(app.project_namespace._state_store, 'load', _unreadable_after_save)

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=namespace,
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'namespace_signature_handoff_failed'
    assert result.diagnostics['graph_published'] is False
    assert result.diagnostics['lease_or_lifecycle_written'] is True
    rollback = result.diagnostics['signature_rollback']
    assert rollback['attempted'] is True
    assert rollback['complete'] is False
    assert rollback['namespace']['attempted'] is True
    assert rollback['namespace']['complete'] is False
    assert rollback['namespace']['state'] == 'unverified'
    handoff = result.diagnostics['namespace_signature_handoff']
    assert handoff['written'] is False
    assert handoff['reason'] == 'namespace_signature_write_unverified'
    assert handoff['write_attempted_at'] is not None
    assert handoff['successor'] is not None
    assert app.service_graph is old_graph
    assert app.mount_manager.load_state().config_signature == old_signature
    assert app.lifecycle_store.load().config_signature == old_signature
    move_recovery = result.diagnostics['move_recovery']
    assert move_recovery['recovery_required'] is True
    marker = MoveRecoveryStore(app.paths).load()
    assert marker is not None
    assert marker.recovery_required is True
    assert marker.reason == 'signature_rollback_incomplete'


def test_reload_transaction_foreign_namespace_write_conflicts_and_fences(tmp_path, monkeypatch) -> None:
    """A concurrent write after the save conflicts and is preserved, not undone."""
    app = _started_app(tmp_path / 'repo-handoff-foreign-write', BASE_CONFIG)
    old_graph = app.service_graph
    new_graph = _build_graph(app, ADD_AGENT_CONFIG, version=2)
    namespace = _namespace(app)
    state_store = ProjectNamespaceStateStore(app.paths)
    real_load = state_store.load
    real_save = state_store.save

    def _save_then_foreign_write(state):
        real_save(state)
        persisted = real_load()
        # A concurrent writer replaces the record before the write is verified.
        real_save(
            ProjectNamespaceState.from_record(
                {**persisted.to_record(), 'namespace_epoch': persisted.namespace_epoch + 1}
            )
        )

    monkeypatch.setattr(app.project_namespace._state_store, 'save', _save_then_foreign_write)

    result = publish_additive_reload_transaction(
        app,
        new_graph,
        namespace=namespace,
        namespace_patch_result=_namespace_patch_result(),
        runtime_mount_result=_runtime_mount_result(),
    )

    assert result.status == 'failed'
    assert result.diagnostics['reason'] == 'namespace_signature_handoff_failed'
    rollback = result.diagnostics['signature_rollback']
    assert rollback['complete'] is False
    assert rollback['namespace']['state'] == 'conflict'
    assert rollback['namespace']['complete'] is False
    # The newer/unknown record is preserved, never blindly overwritten.
    assert state_store.load().namespace_epoch == 4
    move_recovery = result.diagnostics['move_recovery']
    assert move_recovery['recovery_required'] is True
    assert MoveRecoveryStore(app.paths).load() is not None
    assert MoveRecoveryStore(app.paths).load().recovery_required is True
    assert app.service_graph is old_graph


def _project(project_root: Path, config_text: str) -> Path:
    project_root.mkdir(parents=True, exist_ok=True)
    config_path = project_root / '.ccb' / 'ccb.config'
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(config_text, encoding='utf-8')
    return project_root
