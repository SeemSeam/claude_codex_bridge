from __future__ import annotations

from pathlib import Path
from time import time
from types import SimpleNamespace

import pytest

from agents.models import (
    AgentRuntime,
    AgentSpec,
    AgentState,
    PermissionMode,
    QueuePolicy,
    RestoreMode,
    RuntimeBindingSource,
    RuntimeMode,
    WorkspaceMode,
)
from agents.store import AgentRuntimeStore
import ccbd.start_runtime.agent_runtime as agent_runtime_module
import ccbd.start_runtime.agent_runtime_binding as agent_runtime_binding_module
from ccbd.services.registry import AgentRegistry
from ccbd.services.runtime import RuntimeService
from ccbd.services.project_namespace_pane import ProjectNamespacePaneRecord
from ccbd.start_runtime.agent_runtime import start_agent_runtime
from cli.services.provider_binding import AgentBinding
from cli.services.runtime_launch import RuntimeLaunchResult
from project.ids import compute_project_id
from project.resolver import ProjectContext
from storage.paths import PathLayout
from terminal_runtime.tmux_identity import pane_visual


class _RuntimeService:
    def __init__(self) -> None:
        self.attach_calls: list[dict[str, object]] = []
        self.mount_attach_calls: list[dict[str, object]] = []
        self.restore_calls: list[str] = []
        self._registry = _Registry()

    def attach(self, **kwargs):
        self.attach_calls.append(kwargs)
        binding_source = SimpleNamespace(value=kwargs['binding_source'])
        return SimpleNamespace(
            agent_name=kwargs['agent_name'],
            runtime_ref=kwargs['runtime_ref'],
            session_ref=kwargs['session_ref'],
            lifecycle_state=kwargs['lifecycle_state'],
            desired_state=None,
            reconcile_state=None,
            binding_source=binding_source,
            provider='codex',
            terminal_backend=kwargs['terminal_backend'],
            tmux_socket_name=kwargs['tmux_socket_name'],
            tmux_socket_path=kwargs['tmux_socket_path'],
            tmux_window_name=kwargs['tmux_window_name'],
            tmux_window_id=kwargs['tmux_window_id'],
            pane_id=kwargs['pane_id'],
            active_pane_id=kwargs['active_pane_id'],
            pane_state=kwargs['pane_state'],
            runtime_pid=kwargs['runtime_pid'],
            runtime_root=kwargs['runtime_root'],
            runtime_generation=kwargs.get('binding_generation', 1),
            daemon_generation=7,
            started_at='2026-04-21T00:00:00Z',
            last_seen_at='2026-04-21T00:00:01Z',
        )

    def attach_mount_attempt_authority(self, **kwargs):
        self.mount_attach_calls.append(kwargs)
        return self.attach(**{key: value for key, value in kwargs.items() if key != 'attempt_id'}), True

    def restore(self, agent_name: str):
        self.restore_calls.append(agent_name)


class _Registry:
    def __init__(self, runtime: AgentRuntime | None = None) -> None:
        self._runtime = runtime

    def get(self, agent_name: str):
        assert agent_name == 'agent1'
        return self._runtime


def _binding(**overrides) -> AgentBinding:
    values = {
        'runtime_ref': 'tmux:%5',
        'session_ref': 'session-5',
        'provider': 'codex',
        'runtime_root': '/tmp/runtime',
        'runtime_pid': 55,
        'session_file': '/tmp/session.json',
        'session_id': 'session-5',
        'tmux_socket_name': 'sock-a',
        'tmux_socket_path': '/tmp/ccb.sock',
        'terminal': 'tmux',
        'pane_id': '%5',
        'active_pane_id': '%5',
        'pane_title_marker': 'agent1',
        'pane_state': 'alive',
    }
    values.update(overrides)
    return AgentBinding(**values)


def _runtime(**overrides) -> AgentRuntime:
    values = {
        'agent_name': 'agent1',
        'state': AgentState.STARTING,
        'pid': None,
        'started_at': '2026-04-21T00:00:00Z',
        'last_seen_at': '2026-04-21T00:00:01Z',
        'runtime_ref': 'tmux:%5',
        'session_ref': 'session-5',
        'workspace_path': '/tmp/ws',
        'project_id': 'proj-1',
        'backend_type': 'pane-backed',
        'queue_depth': 0,
        'socket_path': None,
        'health': 'starting',
        'provider': 'codex',
        'runtime_root': '/tmp/runtime',
        'runtime_pid': 55,
        'terminal_backend': 'tmux',
        'pane_id': '%5',
        'active_pane_id': '%5',
        'pane_title_marker': 'agent1',
        'pane_state': 'alive',
        'binding_generation': 2,
        'daemon_generation': 7,
        'runtime_generation': 2,
        'managed_by': 'ccbd',
        'binding_source': RuntimeBindingSource.PROVIDER_SESSION,
        'reconcile_state': 'starting',
        'mount_attempt_id': 'mount-123',
    }
    values.update(overrides)
    return AgentRuntime(**values)


def test_start_agent_runtime_degrades_unresolved_stale_binding() -> None:
    runtime_service = _RuntimeService()

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=True),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=None,
        raw_binding=None,
        stale_binding=True,
        assigned_pane_id='%9',
        style_index=0,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=2,
        ensure_agent_runtime_fn=lambda *args, **kwargs: RuntimeLaunchResult(launched=False, binding=None),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: None,
        same_tmux_socket_path_fn=lambda left, right: left == right,
    )

    assert execution.agent_result.action == 'degraded'
    assert execution.agent_result.health == 'degraded'
    assert execution.agent_result.failure_reason == 'stale_binding_unresolved'
    assert execution.actions_taken == ('degraded_stale_binding:agent1',)
    assert runtime_service.restore_calls == []


def test_start_agent_runtime_records_namespace_pane_without_provider_binding() -> None:
    runtime_service = _RuntimeService()

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=True),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='fake-codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=None,
        raw_binding=None,
        stale_binding=False,
        assigned_pane_id='%9',
        style_index=0,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=2,
        ensure_agent_runtime_fn=lambda *args, **kwargs: RuntimeLaunchResult(launched=False, binding=None),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: None,
        same_tmux_socket_path_fn=lambda left, right: left == right,
        window_name='main',
    )

    assert execution.agent_result.action == 'attached'
    assert execution.agent_result.runtime_ref == 'tmux:%9'
    assert execution.agent_result.session_ref is None
    assert execution.agent_result.terminal_backend == 'tmux'
    assert execution.agent_result.pane_id == '%9'
    assert execution.agent_result.active_pane_id == '%9'
    assert execution.agent_result.tmux_socket_path == '/tmp/ccb.sock'
    assert execution.agent_result.tmux_window_name == 'main'
    assert execution.runtime_pane_id == '%9'
    assert execution.project_socket_active_pane_id == '%9'
    assert execution.socket_name == '/tmp/ccb.sock'
    assert runtime_service.attach_calls[-1]['runtime_ref'] == 'tmux:%9'
    assert runtime_service.attach_calls[-1]['pane_id'] == '%9'
    assert runtime_service.attach_calls[-1]['tmux_window_name'] == 'main'
    assert runtime_service.restore_calls == ['agent1']
    assert 'restore_runtime:agent1' in execution.actions_taken


def test_start_agent_runtime_reuses_binding_without_restore_bookkeeping() -> None:
    runtime_service = _RuntimeService()
    binding = _binding()
    relabel_calls: list[dict[str, object]] = []

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=True),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=binding,
        raw_binding=binding,
        stale_binding=False,
        assigned_pane_id=None,
        style_index=1,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=3,
        ensure_agent_runtime_fn=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('should not relaunch')),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: relabel_calls.append(kwargs) or '%5',
        same_tmux_socket_path_fn=lambda left, right: left == right,
        window_name='main',
    )

    assert execution.agent_result.action == 'attached'
    assert execution.actions_taken == (
        'relabel_runtime_pane:agent1:%5',
        'reuse_binding:agent1',
    )
    assert execution.runtime_pane_id == '%5'
    assert execution.project_socket_active_pane_id == '%5'
    assert runtime_service.restore_calls == []
    assert relabel_calls[-1]['window_name'] == 'main'
    assert runtime_service.attach_calls[-1]['tmux_window_name'] == 'main'
    assert execution.agent_result.tmux_window_name == 'main'
    assert execution.agent_result.provider_prepare_count == 0
    assert execution.agent_result.duration_ms is not None


def test_start_agent_runtime_preserves_restored_health_on_reuse() -> None:
    runtime_service = _RuntimeService()
    runtime_service._registry = _Registry(
        _runtime(
            state=AgentState.IDLE,
            health='restored',
            reconcile_state='steady',
            mount_attempt_id=None,
        )
    )
    binding = _binding()

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=True),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=binding,
        raw_binding=binding,
        stale_binding=False,
        assigned_pane_id=None,
        style_index=1,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=3,
        ensure_agent_runtime_fn=lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError('should not relaunch')
        ),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: '%5',
        same_tmux_socket_path_fn=lambda left, right: left == right,
        window_name='main',
    )

    assert execution.agent_result.action == 'attached'
    assert runtime_service.attach_calls[-1]['health'] is None
    assert runtime_service.restore_calls == []


def test_start_agent_runtime_reports_final_restored_authority() -> None:
    class RestoringRuntimeService(_RuntimeService):
        def attach(self, **kwargs):
            attached = super().attach(**kwargs)
            attached.health = kwargs['health'] or 'healthy'
            self._registry._runtime = attached
            return attached

        def restore(self, agent_name: str):
            super().restore(agent_name)
            current = self._registry.get(agent_name)
            values = vars(current).copy()
            values['health'] = 'restored'
            self._registry._runtime = SimpleNamespace(**values)

    runtime_service = RestoringRuntimeService()
    launched_binding = _binding()

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=True),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=None,
        raw_binding=None,
        stale_binding=False,
        assigned_pane_id='%5',
        style_index=0,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=3,
        ensure_agent_runtime_fn=lambda *args, **kwargs: RuntimeLaunchResult(
            launched=True,
            binding=launched_binding,
        ),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: '%5',
        same_tmux_socket_path_fn=lambda left, right: left == right,
        window_name='main',
    )

    assert execution.agent_result.action == 'launched'
    assert execution.agent_result.health == 'restored'
    assert runtime_service._registry.get('agent1').health == 'restored'


def test_real_runtime_service_warm_reuse_preserves_restored_without_store_write(
    tmp_path: Path,
) -> None:
    layout = PathLayout(tmp_path)
    spec = AgentSpec(
        name='agent1',
        provider='codex',
        target='.',
        workspace_mode=WorkspaceMode.INPLACE,
        workspace_root=None,
        runtime_mode=RuntimeMode.PANE_BACKED,
        restore_default=RestoreMode.AUTO,
        permission_default=PermissionMode.AUTO,
        queue_policy=QueuePolicy.SERIAL_PER_AGENT,
    )
    config = SimpleNamespace(agents={'agent1': spec})
    runtime_store = AgentRuntimeStore(layout)
    existing = _runtime(
        state=AgentState.IDLE,
        pid=55,
        health='restored',
        desired_state='mounted',
        reconcile_state='steady',
        lifecycle_state='idle',
        mount_attempt_id=None,
        tmux_socket_name='sock-a',
        tmux_socket_path='/tmp/ccb.sock',
        session_file='/tmp/session.json',
        session_id='session-5',
        slot_key='agent1',
    )
    runtime_store.save(existing)
    registry = AgentRegistry(layout, config, runtime_store=runtime_store)
    service = RuntimeService(
        layout,
        registry,
        'proj-1',
        clock=lambda: existing.last_seen_at,
    )
    writes_before = runtime_store.save_count
    binding = _binding()

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=True),
        runtime_service=service,
        agent_name='agent1',
        spec=spec,
        plan=SimpleNamespace(workspace_path=Path('/tmp/ws')),
        binding=binding,
        raw_binding=binding,
        stale_binding=False,
        assigned_pane_id=None,
        style_index=0,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=3,
        ensure_agent_runtime_fn=lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError('should not relaunch')
        ),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: None,
        same_tmux_socket_path_fn=lambda left, right: left == right,
    )

    persisted = registry.get('agent1')
    assert execution.agent_result.action == 'attached'
    assert execution.agent_result.health == 'restored'
    assert persisted is not None and persisted.health == 'restored'
    assert runtime_store.save_count == writes_before
    assert 'restore_runtime:agent1' not in execution.actions_taken


def test_start_agent_runtime_skips_current_reused_pane_identity() -> None:
    runtime_service = _RuntimeService()
    binding = _binding()
    visual = pane_visual(
        project_id='proj-1',
        slot_key='agent1',
        order_index=1,
        is_cmd=False,
        role='agent',
    )
    record = ProjectNamespacePaneRecord(
        pane_id='%5',
        session_name='ccb-demo',
        window_id='@1',
        window_name='main',
        pane_title='agent1',
        role='agent',
        slot_key='agent1',
        ccb_window='main',
        agent_label='agent1',
        label_style=visual.label_style,
        border_style=visual.border_style,
        active_border_style=visual.active_border_style,
        project_id='proj-1',
        managed_by='ccbd',
        namespace_epoch=3,
        alive=True,
    )

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=False),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=binding,
        raw_binding=binding,
        stale_binding=False,
        assigned_pane_id=None,
        style_index=1,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=3,
        namespace_pane_records={'%5': record},
        ensure_agent_runtime_fn=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('should not relaunch')),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: (_ for _ in ()).throw(
            AssertionError('current pane identity must not be rewritten')
        ),
        same_tmux_socket_path_fn=lambda left, right: left == right,
        window_name='main',
    )

    assert execution.agent_result.action == 'attached'
    assert execution.actions_taken == ('reuse_binding:agent1',)


def test_start_agent_runtime_relaunches_and_tracks_project_socket_pane() -> None:
    runtime_service = _RuntimeService()
    launched_binding = _binding(runtime_ref='tmux:%7', session_ref='session-7', pane_id='%7', active_pane_id='%7')

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=True),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=None,
        raw_binding=_binding(runtime_ref='tmux:%3'),
        stale_binding=True,
        assigned_pane_id='%7',
        style_index=2,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=4,
        ensure_agent_runtime_fn=lambda *args, **kwargs: RuntimeLaunchResult(launched=True, binding=launched_binding),
        launch_binding_hint_fn=lambda **kwargs: 'hint',
        relabel_project_namespace_pane_fn=lambda **kwargs: '%7',
        same_tmux_socket_path_fn=lambda left, right: left == right,
        provider_prepared=True,
        provider_prepare_ms=12.5,
        binding_reject_reason='namespace_epoch_mismatch',
    )

    assert execution.agent_result.action == 'relaunched'
    assert execution.actions_taken == (
        'relabel_runtime_pane:agent1:%7',
        'relaunch_runtime:agent1',
        'restore_runtime:agent1',
    )
    assert execution.runtime_pane_id == '%7'
    assert execution.project_socket_active_pane_id == '%7'
    assert runtime_service.attach_calls[-1]['runtime_ref'] == 'tmux:%7'
    assert runtime_service.restore_calls == ['agent1']
    assert execution.agent_result.provider_prepare_count == 1
    assert execution.agent_result.provider_prepare_ms == 12.5
    assert execution.agent_result.binding_reject_reason == 'namespace_epoch_mismatch'


def test_start_agent_runtime_launches_herdr_assigned_pane_even_with_existing_binding() -> None:
    runtime_service = _RuntimeService()
    existing_binding = _binding(
        runtime_ref='mux:w1:p3',
        session_ref='old-session',
        terminal='mux',
        tmux_socket_name=None,
        tmux_socket_path=None,
        pane_id='w1:p3',
        active_pane_id='w1:p3',
        pane_state='unknown',
        runtime_pid=None,
    )
    launched_binding = _binding(
        runtime_ref='herdr:w1:p3',
        session_ref='session-herdr-1',
        terminal='herdr',
        tmux_socket_name=None,
        tmux_socket_path=None,
        pane_id='w1:p3',
        active_pane_id='w1:p3',
        pane_state='alive',
        runtime_pid=901,
    )
    ensure_calls: list[dict[str, object]] = []

    def ensure_runtime(*args, **kwargs):
        del args
        ensure_calls.append(dict(kwargs))
        return RuntimeLaunchResult(launched=True, binding=launched_binding)

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=False),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=existing_binding,
        raw_binding=existing_binding,
        stale_binding=False,
        assigned_pane_id='w1:p3',
        assigned_pane_ref={
            'backend_impl': 'herdr',
            'pane_id': 'w1:p3',
            'session_name': 'ccb-herdr-session',
            'window_name': 'main',
            'agent_slug': 'agent1',
        },
        namespace_ref={
            'backend_family': 'herdr-native',
            'backend_impl': 'herdr',
            'namespace_id': 'w1',
            'session_name': 'ccb-herdr-session',
            'ipc_kind': 'herdr_socket',
            'ipc_ref': 'herdr://local',
            'restore_token': None,
        },
        style_index=0,
        project_id='proj-1',
        tmux_socket_path=None,
        namespace_backend_impl='herdr',
        namespace_epoch=1,
        ensure_agent_runtime_fn=ensure_runtime,
        launch_binding_hint_fn=lambda **kwargs: existing_binding,
        relabel_project_namespace_pane_fn=lambda **kwargs: 'w1:p3',
        same_tmux_socket_path_fn=lambda left, right: left == right,
        window_name='main',
    )

    assert len(ensure_calls) == 1
    assert ensure_calls[0]['assigned_pane_ref']['backend_impl'] == 'herdr'
    assert execution.agent_result.action == 'launched'
    assert execution.actions_taken == (
        'relabel_runtime_pane:agent1:w1:p3',
        'launch_runtime:agent1',
    )
    assert runtime_service.attach_calls[-1]['terminal_backend'] == 'herdr'
    assert runtime_service.attach_calls[-1]['pane_id'] == 'w1:p3'


def test_start_agent_runtime_records_exact_boundary_timings(monkeypatch) -> None:
    now_ns = 0

    def monotonic_ns() -> int:
        return now_ns

    def advance_ms(value: int) -> None:
        nonlocal now_ns
        now_ns += value * 1_000_000

    monkeypatch.setattr(agent_runtime_module, 'monotonic_ns', monotonic_ns)
    monkeypatch.setattr(agent_runtime_binding_module, 'monotonic_ns', monotonic_ns)

    runtime_service = _RuntimeService()
    original_attach = runtime_service.attach
    original_restore = runtime_service.restore

    def attach(**kwargs):
        advance_ms(5)
        return original_attach(**kwargs)

    def restore(agent_name: str):
        advance_ms(7)
        return original_restore(agent_name)

    runtime_service.attach = attach
    runtime_service.restore = restore
    launched_binding = _binding(runtime_ref='tmux:%7', pane_id='%7', active_pane_id='%7')

    def ensure_agent_runtime(*args, **kwargs):
        advance_ms(11)
        return RuntimeLaunchResult(
            launched=True,
            binding=launched_binding,
            timings_ms={
                'build_start_cmd': 4.0,
                'binding_resolve': 3.0,
                'unattributed': 4.0,
            },
        )

    def relabel_project_namespace_pane(**kwargs):
        advance_ms(2)
        return '%7'

    def same_tmux_socket_path(left, right):
        advance_ms(3)
        return left == right

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=True),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(name='agent1', provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=None,
        raw_binding=None,
        stale_binding=False,
        assigned_pane_id='%7',
        style_index=0,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=1,
        ensure_agent_runtime_fn=ensure_agent_runtime,
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=relabel_project_namespace_pane,
        same_tmux_socket_path_fn=same_tmux_socket_path,
    )

    assert execution.agent_result.duration_ms == 28.0
    assert execution.agent_result.timings_ms == {
        'prepare_launch_context': 0.0,
        'pane_and_runtime_facts': 5.0,
        'build_start_cmd': 4.0,
        'tmux_respawn': 0.0,
        'pane_identity': 0.0,
        'pane_agent_report': 0.0,
        'session_write': 0.0,
        'provider_post_launch': 0.0,
        'binding_resolve': 3.0,
        'unattributed': 4.0,
        'authority_commit': 5.0,
        'restore_bookkeeping': 7.0,
    }
    record = execution.agent_result.to_record()
    assert type(execution.agent_result).from_record(record).timings_ms == execution.agent_result.timings_ms
    record.pop('timings_ms')
    assert type(execution.agent_result).from_record(record).timings_ms == {}


def test_start_agent_runtime_attaches_structured_failure_without_wrapping(monkeypatch) -> None:
    now_ns = 0

    def monotonic_ns() -> int:
        return now_ns

    def advance_ms(value: int) -> None:
        nonlocal now_ns
        now_ns += value * 1_000_000

    monkeypatch.setattr(agent_runtime_module, 'monotonic_ns', monotonic_ns)
    monkeypatch.setattr(agent_runtime_binding_module, 'monotonic_ns', monotonic_ns)
    original_error = RuntimeError('provider launch failed')

    def ensure_agent_runtime(*args, **kwargs):
        del args, kwargs
        advance_ms(11)
        setattr(
            original_error,
            'ccb_startup_timings_ms',
            {'build_start_cmd': 4.0, 'unattributed': 7.0},
        )
        raise original_error

    with pytest.raises(RuntimeError, match='provider launch failed') as captured:
        start_agent_runtime(
            context=object(),
            command=SimpleNamespace(restore=False),
            runtime_service=_RuntimeService(),
            agent_name='agent1',
            spec=SimpleNamespace(provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
            plan=SimpleNamespace(workspace_path='/tmp/ws'),
            binding=None,
            raw_binding=None,
            stale_binding=False,
            assigned_pane_id='%7',
            style_index=0,
            project_id='proj-1',
            tmux_socket_path='/tmp/ccb.sock',
            namespace_epoch=1,
            ensure_agent_runtime_fn=ensure_agent_runtime,
            launch_binding_hint_fn=lambda **kwargs: None,
            relabel_project_namespace_pane_fn=lambda **kwargs: None,
            same_tmux_socket_path_fn=lambda left, right: left == right,
            provider_prepared=True,
            provider_prepare_ms=2.0,
        )

    assert captured.value is original_error
    failed = getattr(original_error, 'ccb_startup_agent_result')
    assert failed.agent_name == 'agent1'
    assert failed.provider == 'codex'
    assert failed.action == 'failed'
    assert failed.health == 'failed'
    assert failed.failure_reason == 'provider launch failed'
    assert failed.provider_prepare_count == 1
    assert failed.provider_prepare_ms == 2.0
    assert failed.duration_ms == 11.0
    assert failed.timings_ms == {
        'prepare_launch_context': 0.0,
        'pane_and_runtime_facts': 0.0,
        'build_start_cmd': 4.0,
        'tmux_respawn': 0.0,
        'pane_identity': 0.0,
        'pane_agent_report': 0.0,
        'session_write': 0.0,
        'provider_post_launch': 0.0,
        'binding_resolve': 0.0,
        'authority_commit': 0.0,
        'restore_bookkeeping': 0.0,
        'unattributed': 7.0,
    }
    assert sum(failed.timings_ms.values()) <= failed.duration_ms


@pytest.mark.parametrize(
    ('failure_kind', 'timing_field', 'expected_duration'),
    (
        ('authority_commit', 'authority_commit', 5.0),
        ('mount_attempt_authority', 'authority_commit', 5.0),
        ('restore_bookkeeping', 'restore_bookkeeping', 7.0),
    ),
)
def test_start_agent_runtime_keeps_structured_failure_after_launch(
    monkeypatch,
    failure_kind: str,
    timing_field: str,
    expected_duration: float,
) -> None:
    now_ns = 0

    def monotonic_ns() -> int:
        return now_ns

    def advance_ms(value: int) -> None:
        nonlocal now_ns
        now_ns += value * 1_000_000

    monkeypatch.setattr(agent_runtime_module, 'monotonic_ns', monotonic_ns)
    monkeypatch.setattr(agent_runtime_binding_module, 'monotonic_ns', monotonic_ns)
    runtime_service = _RuntimeService()
    original_error = RuntimeError(f'{failure_kind} failed')
    if failure_kind == 'authority_commit':
        def attach(**_kwargs):
            advance_ms(5)
            raise original_error

        runtime_service.attach = attach
        restore = False
    elif failure_kind == 'mount_attempt_authority':
        runtime_service._registry = _Registry(_runtime())

        def attach_mount_attempt_authority(**_kwargs):
            advance_ms(5)
            raise original_error

        runtime_service.attach_mount_attempt_authority = attach_mount_attempt_authority
        restore = False
    else:
        def restore_agent(_agent_name: str):
            advance_ms(7)
            raise original_error

        runtime_service.restore = restore_agent
        restore = True

    launched_binding = _binding(
        runtime_ref='tmux:%7',
        session_ref='session-7',
        pane_id='%7',
        active_pane_id='%7',
    )
    with pytest.raises(RuntimeError, match=failure_kind) as captured:
        start_agent_runtime(
            context=object(),
            command=SimpleNamespace(restore=restore),
            runtime_service=runtime_service,
            agent_name='agent1',
            spec=SimpleNamespace(provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
            plan=SimpleNamespace(workspace_path='/tmp/ws'),
            binding=None,
            raw_binding=None,
            stale_binding=False,
            assigned_pane_id='%7',
            style_index=0,
            project_id='proj-1',
            tmux_socket_path='/tmp/ccb.sock',
            namespace_epoch=1,
            ensure_agent_runtime_fn=lambda *args, **kwargs: RuntimeLaunchResult(
                launched=True,
                binding=launched_binding,
            ),
            launch_binding_hint_fn=lambda **kwargs: None,
            relabel_project_namespace_pane_fn=lambda **kwargs: '%7',
            same_tmux_socket_path_fn=lambda left, right: left == right,
        )

    assert captured.value is original_error
    failed = getattr(original_error, 'ccb_startup_agent_result')
    assert failed.action == 'failed'
    assert failed.health == 'failed'
    assert failed.failure_reason == f'{failure_kind} failed'
    assert failed.duration_ms == expected_duration
    assert failed.timings_ms[timing_field] == expected_duration
    assert sum(failed.timings_ms.values()) <= failed.duration_ms


def test_start_agent_runtime_uses_runtime_service_for_helper_ownership(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo'
    config_dir = project_root / '.ccb'
    config_dir.mkdir(parents=True)
    context = SimpleNamespace(
        paths=PathLayout(project_root),
        project=ProjectContext(
            cwd=project_root,
            project_root=project_root,
            config_dir=config_dir,
            project_id=compute_project_id(project_root),
            source='test',
        ),
    )
    runtime_service = _RuntimeService()
    launched_binding = _binding(
        runtime_ref='tmux:%7',
        session_ref='session-7',
        pane_id='%7',
        active_pane_id='%7',
        runtime_root=str(tmp_path / 'runtime'),
    )
    runtime_dir = Path(launched_binding.runtime_root)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    (runtime_dir / 'bridge.pid').write_text('5511\n', encoding='utf-8')

    start_agent_runtime(
        context=context,
        command=SimpleNamespace(restore=False),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(name='agent1', provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=None,
        raw_binding=None,
        stale_binding=False,
        assigned_pane_id='%7',
        style_index=0,
        project_id=context.project.project_id,
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=1,
        ensure_agent_runtime_fn=lambda *args, **kwargs: RuntimeLaunchResult(launched=True, binding=launched_binding),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: '%7',
        same_tmux_socket_path_fn=lambda left, right: left == right,
    )

    assert runtime_service.attach_calls


def test_start_agent_runtime_uses_mount_attempt_scoped_attach_during_supervision_starting() -> None:
    runtime_service = _RuntimeService()
    runtime_service._registry = _Registry(_runtime())
    binding = _binding(runtime_ref='tmux:%7', session_ref='session-7', pane_id='%7', active_pane_id='%7')

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=False),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=binding,
        raw_binding=binding,
        stale_binding=False,
        assigned_pane_id=None,
        style_index=1,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=3,
        ensure_agent_runtime_fn=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('should not relaunch')),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: '%7',
        same_tmux_socket_path_fn=lambda left, right: left == right,
    )

    assert execution.agent_result.action == 'attached'
    assert len(runtime_service.mount_attach_calls) == 1
    assert runtime_service.mount_attach_calls[0]['attempt_id'] == 'mount-123'
    assert runtime_service.attach_calls == [
        {
            'agent_name': 'agent1',
            'workspace_path': '/tmp/ws',
            'backend_type': 'pane-backed',
            'runtime_ref': 'tmux:%7',
            'session_ref': 'session-7',
            'health': 'healthy',
            'provider': 'codex',
            'runtime_root': '/tmp/runtime',
            'runtime_pid': 55,
            'terminal_backend': 'tmux',
            'pane_id': '%7',
            'active_pane_id': '%7',
            'pane_title_marker': 'agent1',
            'pane_state': 'alive',
            'tmux_socket_name': 'sock-a',
            'tmux_socket_path': '/tmp/ccb.sock',
            'tmux_window_name': None,
            'tmux_window_id': None,
            'session_file': '/tmp/session.json',
            'session_id': 'session-5',
            'slot_key': 'agent1',
            'window_id': None,
            'workspace_epoch': None,
            'lifecycle_state': execution.agent_result.lifecycle_state,
            'managed_by': 'ccbd',
            'binding_source': 'provider-session',
        }
    ]


def test_start_agent_runtime_fails_closed_when_mount_attempt_is_superseded() -> None:
    runtime_service = _RuntimeService()
    current = _runtime()
    runtime_service._registry = _Registry(current)

    def superseded(**_kwargs):
        return current, False

    runtime_service.attach_mount_attempt_authority = superseded
    launched_binding = _binding(
        runtime_ref='tmux:%7',
        session_ref='session-7',
        pane_id='%7',
        active_pane_id='%7',
    )

    with pytest.raises(RuntimeError, match='mount attempt authority was superseded') as captured:
        start_agent_runtime(
            context=object(),
            command=SimpleNamespace(restore=True),
            runtime_service=runtime_service,
            agent_name='agent1',
            spec=SimpleNamespace(provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
            plan=SimpleNamespace(workspace_path='/tmp/ws'),
            binding=None,
            raw_binding=None,
            stale_binding=False,
            assigned_pane_id='%7',
            style_index=0,
            project_id='proj-1',
            tmux_socket_path='/tmp/ccb.sock',
            namespace_epoch=1,
            ensure_agent_runtime_fn=lambda *args, **kwargs: RuntimeLaunchResult(
                launched=True,
                binding=launched_binding,
            ),
            launch_binding_hint_fn=lambda **kwargs: None,
            relabel_project_namespace_pane_fn=lambda **kwargs: '%7',
            same_tmux_socket_path_fn=lambda left, right: left == right,
        )

    assert runtime_service.restore_calls == []
    failed = getattr(captured.value, 'ccb_startup_agent_result')
    assert failed.action == 'failed'
    assert failed.failure_reason == 'startup mount attempt authority was superseded for agent1'


class _FakeProcessSource:
    platform = 'linux'

    def __init__(self, processes: dict[int, tuple[int, int, str]], *, mutate_after_first_info=None) -> None:
        self._processes = dict(processes)
        self._started_at = time()
        self._mutate_after_first_info = mutate_after_first_info
        self._info_calls: dict[int, int] = {}

    def info(self, pid: int):
        from resource_usage.process_source import ProcessInfo

        if pid not in self._processes:
            raise ProcessLookupError(pid)
        count = self._info_calls.get(pid, 0) + 1
        self._info_calls[pid] = count
        ppid, start, name = self._processes[pid]
        if count > 1 and callable(self._mutate_after_first_info):
            ppid, start, name = self._mutate_after_first_info(pid, ppid, start, name)
        return ProcessInfo(pid=pid, ppid=ppid, start=start, started_at=self._started_at, name=name)

    def children(self, pid: int) -> list[int]:
        return [child for child, (ppid, _, _) in self._processes.items() if ppid == pid]


def _tmux_pane_record(**overrides) -> ProjectNamespacePaneRecord:
    values = {
        'pane_id': '%7',
        'session_name': 'ccb-demo',
        'window_id': '@1',
        'window_name': 'main',
        'pane_title': 'agent1',
        'role': 'agent',
        'slot_key': 'agent1',
        'ccb_window': 'main',
        'agent_label': 'agent1',
        'ccb_session_id': 'ccb-agent1-launch1',
        'project_id': 'proj-1',
        'managed_by': 'ccbd',
        'namespace_epoch': 3,
        'alive': True,
        'pane_pid': 42010,
        'pane_current_command': 'bun',
    }
    values.update(overrides)
    return ProjectNamespacePaneRecord(**values)


@pytest.mark.parametrize(
    ('provider', 'pane_pid', 'pane_command', 'processes', 'stale_binding', 'expected_action', 'expected_pid'),
    [
        ('omp', 42010, 'bun', {42010: (100, 10, 'bun')}, False, 'launched', 42010),
        ('omp', 42011, 'omp', {42011: (100, 10, 'omp')}, False, 'launched', 42011),
        ('pi', 42020, 'node', {42020: (100, 10, 'node')}, True, 'relaunched', 42020),
        ('pi', 42021, 'pi', {42021: (100, 10, 'pi')}, False, 'launched', 42021),
        # sh -lc wrapped launch: pane_pid is shell, unique direct child is provider -> persist child PID.
        ('omp', 42030, 'bun', {42030: (100, 10, 'sh'), 42031: (42030, 12, 'bun')}, False, 'launched', 42031),
        ('pi', 42040, 'node', {42040: (100, 10, 'bash'), 42041: (42040, 12, 'node')}, False, 'launched', 42041),
        ('omp', 42050, 'bun', {42050: (100, 10, 'sh')}, True, 'relaunched', None),
    ],
)
def test_start_agent_runtime_persists_verified_tmux_launch_pane_pid(
    tmp_path: Path,
    provider: str,
    pane_pid: int,
    pane_command: str,
    processes: dict[int, tuple[int, int, str]],
    stale_binding: bool,
    expected_action: str,
    expected_pid: int | None,
) -> None:
    layout = PathLayout(tmp_path)
    spec = AgentSpec(
        name='agent1',
        provider=provider,
        target='.',
        workspace_mode=WorkspaceMode.INPLACE,
        workspace_root=None,
        runtime_mode=RuntimeMode.PANE_BACKED,
        restore_default=RestoreMode.AUTO,
        permission_default=PermissionMode.AUTO,
        queue_policy=QueuePolicy.SERIAL_PER_AGENT,
    )
    config = SimpleNamespace(agents={'agent1': spec})
    runtime_store = AgentRuntimeStore(layout)
    registry = AgentRegistry(layout, config, runtime_store=runtime_store)
    service = RuntimeService(layout, registry, 'proj-1', clock=lambda: '2026-04-21T00:00:05Z')
    if stale_binding:
        old = service.attach(
            agent_name='agent1', provider=provider, backend_type=spec.runtime_mode.value,
            workspace_path=str(tmp_path), runtime_ref='tmux:%7', pane_id='%7', active_pane_id='%7',
            session_ref=f'session-{provider}', tmux_socket_path='/tmp/ccb.sock', runtime_pid=777,
        )
        assert old.runtime_pid == 777
    launched_binding = _binding(
        provider=provider,
        runtime_ref='tmux:%7',
        session_ref=f'session-{provider}',
        pane_id='%7',
        active_pane_id='%7',
        runtime_pid=None,
        ccb_session_id='ccb-agent1-launch1',
    )
    queried_panes: list[str] = []

    def resolve_pane(pid_arg: str) -> ProjectNamespacePaneRecord:
        queried_panes.append(pid_arg)
        return _tmux_pane_record(pane_pid=pane_pid, pane_current_command=pane_command)

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=False),
        runtime_service=service,
        agent_name='agent1',
        spec=spec,
        plan=SimpleNamespace(workspace_path=tmp_path),
        binding=None,
        raw_binding=None,
        stale_binding=stale_binding,
        assigned_pane_id='%7',
        style_index=0,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        tmux_session_name='ccb-demo',
        namespace_epoch=3,
        window_name='main',
        ensure_agent_runtime_fn=lambda *args, **kwargs: RuntimeLaunchResult(
            launched=True,
            binding=launched_binding,
        ),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: '%7',
        same_tmux_socket_path_fn=lambda left, right: left == right,
        tmux_pane_evidence_resolver=resolve_pane,
        process_source=_FakeProcessSource(processes),
    )

    persisted = runtime_store.load('agent1')
    assert queried_panes == ['%7']
    assert execution.agent_result.action == expected_action
    assert execution.agent_result.runtime_pid == expected_pid
    assert persisted is not None
    assert persisted.runtime_pid == expected_pid
    assert persisted.pid == expected_pid


@pytest.mark.parametrize(
    ('case_name', 'provider', 'binding_overrides', 'record_overrides', 'call_overrides', 'processes'),
    [
        # Kernel PID is shell even when tmux foreground claims bun/node -> MUST reject!
        ('foreground_bun_but_kernel_shell_no_child', 'omp', {}, {'pane_current_command': 'bun'}, {}, {42010: (100, 10, 'bash')}),
        ('foreground_node_but_kernel_shell_no_child', 'pi', {}, {'pane_current_command': 'node'}, {}, {42010: (100, 10, 'sh')}),
        ('arbitrary_bash_shell', 'omp', {}, {'pane_current_command': 'bash'}, {}, {42010: (100, 10, 'bash')}),
        ('arbitrary_sh_shell', 'pi', {}, {'pane_current_command': 'sh'}, {}, {42010: (100, 10, 'sh')}),
        ('shell_with_unrelated_vim_child', 'omp', {}, {'pane_current_command': 'vim'}, {}, {42010: (100, 10, 'bash'), 42011: (42010, 12, 'vim')}),
        ('shell_with_ambiguous_two_bun_children', 'omp', {}, {'pane_current_command': 'bun'}, {}, {42010: (100, 10, 'bash'), 42011: (42010, 12, 'bun'), 42012: (42010, 13, 'bun')}),
        ('shell_with_provider_and_background_job', 'pi', {}, {'pane_current_command': 'node'}, {}, {42010: (100, 10, 'bash'), 42011: (42010, 12, 'node'), 42012: (42010, 13, 'sleep')}),
        ('shell_child_older_than_parent_pid_reuse', 'omp', {}, {'pane_current_command': 'bun'}, {}, {42010: (100, 50, 'bash'), 42011: (42010, 10, 'bun')}),
        ('kernel_interactive_vim', 'omp', {}, {'pane_current_command': 'bun'}, {}, {42010: (100, 10, 'vim')}),
        ('kernel_python_not_omp', 'omp', {}, {'pane_current_command': 'bun'}, {}, {42010: (100, 10, 'python3')}),
        ('kernel_wrong_provider_claude_for_omp', 'omp', {}, {'pane_current_command': 'claude'}, {}, {42010: (100, 10, 'claude')}),
        ('kernel_wrong_provider_codex_for_pi', 'pi', {}, {'pane_current_command': 'codex'}, {}, {42010: (100, 10, 'codex')}),
        ('foreground_unrelated_job_rejects_even_if_root_bun', 'omp', {}, {'pane_current_command': 'vim'}, {}, {42010: (100, 10, 'bun')}),
        # Non-OMP/Pi provider must NOT use tmux launch fallback (behavior unchanged).
        ('non_omp_pi_provider_claude_skipped', 'claude', {}, {'pane_current_command': 'claude'}, {}, {42010: (100, 10, 'claude')}),
        ('non_omp_pi_provider_gemini_skipped', 'gemini', {}, {'pane_current_command': 'node'}, {}, {42010: (100, 10, 'node')}),
        # Generic interpreter without valid launch/namespace/pane ownership MUST reject!
        ('cmd_role_pane', 'omp', {}, {'role': 'cmd'}, {}, {42010: (100, 10, 'bun')}),
        ('another_agent_slot', 'omp', {}, {'slot_key': 'agent2'}, {}, {42010: (100, 10, 'bun')}),
        ('another_agent_label', 'omp', {}, {'agent_label': 'agent2'}, {}, {42010: (100, 10, 'bun')}),
        ('missing_agent_label', 'omp', {}, {'agent_label': None}, {}, {42010: (100, 10, 'bun')}),
        ('missing_session', 'omp', {}, {}, {'tmux_session_name': None}, {42010: (100, 10, 'bun')}),
        ('missing_epoch', 'omp', {}, {}, {'namespace_epoch': None}, {42010: (100, 10, 'bun')}),
        ('rmux_not_tmux', 'omp', {}, {}, {'namespace_backend_impl': 'rmux'}, {42010: (100, 10, 'bun')}),
        ('foreign_project_id', 'omp', {}, {'project_id': 'proj-other'}, {}, {42010: (100, 10, 'bun')}),
        ('unmanaged_pane', 'omp', {}, {'managed_by': 'user'}, {}, {42010: (100, 10, 'bun')}),
        ('stale_ccb_session_id', 'omp', {}, {'ccb_session_id': 'ccb-agent1-old'}, {}, {42010: (100, 10, 'bun')}),
        ('foreign_tmux_session', 'omp', {}, {'session_name': 'ccb-other'}, {}, {42010: (100, 10, 'bun')}),
        ('stale_namespace_epoch', 'omp', {}, {'namespace_epoch': 2}, {}, {42010: (100, 10, 'bun')}),
        ('wrong_window_name', 'omp', {}, {'ccb_window': 'review', 'window_name': 'review'}, {}, {42010: (100, 10, 'bun')}),
        ('another_pane_returned', 'omp', {}, {'pane_id': '%99'}, {}, {42010: (100, 10, 'bun')}),
        ('dead_pane', 'omp', {}, {'alive': False}, {}, {42010: (100, 10, 'bun')}),
        ('stale_binding_socket', 'omp', {'tmux_socket_path': '/tmp/stale.sock'}, {}, {}, {42010: (100, 10, 'bun')}),
        ('mismatched_assigned_pane', 'omp', {}, {}, {'assigned_pane_id': '%8'}, {42010: (100, 10, 'bun')}),
        ('binding_provider_mismatch', 'omp', {'provider': 'pi'}, {}, {}, {42010: (100, 10, 'bun')}),
        ('binding_pane_not_alive', 'omp', {'pane_state': 'unknown'}, {}, {}, {42010: (100, 10, 'bun')}),
    ],
)
def test_start_agent_runtime_rejects_mismatched_tmux_launch_pane_pid(
    case_name: str,
    provider: str,
    binding_overrides: dict[str, object],
    record_overrides: dict[str, object],
    call_overrides: dict[str, object],
    processes: dict[int, tuple[int, int, str]],
) -> None:
    del case_name
    runtime_service = _RuntimeService()
    launched_binding = _binding(
        provider=binding_overrides.get('provider', provider),
        runtime_ref='tmux:%7',
        session_ref='session-7',
        pane_id='%7',
        active_pane_id='%7',
        runtime_pid=None,
        ccb_session_id='ccb-agent1-launch1',
        **{key: value for key, value in binding_overrides.items() if key != 'provider'},
    )
    record = _tmux_pane_record(**record_overrides)
    kwargs = {
        'assigned_pane_id': '%7',
        'tmux_socket_path': '/tmp/ccb.sock',
        'tmux_session_name': 'ccb-demo',
        'namespace_epoch': 3,
        'window_name': 'main',
        **call_overrides,
    }

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=False),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider=provider, runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=None,
        raw_binding=None,
        stale_binding=False,
        style_index=0,
        project_id='proj-1',
        ensure_agent_runtime_fn=lambda *args, **kwargs: RuntimeLaunchResult(
            launched=True,
            binding=launched_binding,
        ),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: '%7',
        same_tmux_socket_path_fn=lambda left, right: left == right,
        tmux_pane_evidence_resolver=lambda pane_id: record,
        process_source=_FakeProcessSource(processes),
        **kwargs,
    )

    assert execution.agent_result.runtime_pid is None
    assert runtime_service.attach_calls[-1]['runtime_pid'] is None


@pytest.mark.parametrize('reused_pid', [42010, 42011])
def test_start_agent_runtime_rejects_shell_or_child_pid_reuse_race(reused_pid) -> None:
    runtime_service = _RuntimeService()
    launched_binding = _binding(
        provider='omp',
        runtime_ref='tmux:%7',
        session_ref='session-7',
        pane_id='%7',
        active_pane_id='%7',
        runtime_pid=None,
        ccb_session_id='ccb-agent1-launch1',
    )
    racing_source = _FakeProcessSource(
        {42010: (100, 10, 'bash'), 42011: (42010, 12, 'bun')},
        mutate_after_first_info=lambda pid, ppid, start, name: (ppid, start + 99, name) if pid == reused_pid else (ppid, start, name),
    )

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=False),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='omp', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=None,
        raw_binding=None,
        stale_binding=False,
        assigned_pane_id='%7',
        style_index=0,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        tmux_session_name='ccb-demo',
        namespace_epoch=3,
        window_name='main',
        ensure_agent_runtime_fn=lambda *args, **kwargs: RuntimeLaunchResult(
            launched=True,
            binding=launched_binding,
        ),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: '%7',
        same_tmux_socket_path_fn=lambda left, right: left == right,
        tmux_pane_evidence_resolver=lambda pane_id: _tmux_pane_record(),
        process_source=racing_source,
    )

    assert execution.agent_result.runtime_pid is None


@pytest.mark.parametrize(
    ('resolver', 'binding_overrides', 'processes'),
    [
        (None, {}, {42010: (100, 10, 'bun')}),
        (lambda pane_id: None, {}, {42010: (100, 10, 'bun')}),
        (lambda pane_id: (_ for _ in ()).throw(RuntimeError('tmux unavailable')), {}, {42010: (100, 10, 'bun')}),
        (lambda pane_id: _tmux_pane_record(pane_pid=None), {}, {42010: (100, 10, 'bun')}),
        (lambda pane_id: _tmux_pane_record(pane_pid=0), {}, {42010: (100, 10, 'bun')}),
        (lambda pane_id: _tmux_pane_record(pane_pid=-12), {}, {42010: (100, 10, 'bun')}),
        (lambda pane_id: _tmux_pane_record(pane_pid=True), {}, {42010: (100, 10, 'bun')}),
        (lambda pane_id: _tmux_pane_record(), {'ccb_session_id': None}, {42010: (100, 10, 'bun')}),
        (lambda pane_id: _tmux_pane_record(pane_pid=42010), {}, {}),
    ],
)
def test_start_agent_runtime_leaves_runtime_pid_none_when_tmux_evidence_missing(
    resolver,
    binding_overrides: dict[str, object],
    processes: dict[int, tuple[int, int, str]],
) -> None:
    runtime_service = _RuntimeService()
    launched_binding = _binding(
        provider='omp',
        runtime_ref='tmux:%7',
        session_ref='session-7',
        pane_id='%7',
        active_pane_id='%7',
        runtime_pid=None,
        ccb_session_id=binding_overrides.get('ccb_session_id', 'ccb-agent1-launch1'),
    )

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=False),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='omp', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=None,
        raw_binding=None,
        stale_binding=False,
        assigned_pane_id='%7',
        style_index=0,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        tmux_session_name='ccb-demo',
        namespace_epoch=3,
        window_name='main',
        ensure_agent_runtime_fn=lambda *args, **kwargs: RuntimeLaunchResult(
            launched=True,
            binding=launched_binding,
        ),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: '%7',
        same_tmux_socket_path_fn=lambda left, right: left == right,
        tmux_pane_evidence_resolver=resolver,
        process_source=_FakeProcessSource(processes),
    )

    assert execution.agent_result.runtime_pid is None
    assert runtime_service.attach_calls[-1]['runtime_pid'] is None


def test_start_agent_runtime_skips_tmux_evidence_on_reuse_existing_pid_and_herdr() -> None:
    # 1. Warm reuse ('attached') must never inspect tmux for a new PID.
    runtime_service = _RuntimeService()
    existing_binding = _binding(
        provider='omp',
        runtime_ref='tmux:%7',
        pane_id='%7',
        active_pane_id='%7',
        runtime_pid=None,
        ccb_session_id='ccb-agent1-launch1',
    )
    start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=False),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='omp', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=existing_binding,
        raw_binding=existing_binding,
        stale_binding=False,
        assigned_pane_id=None,
        style_index=0,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        tmux_session_name='ccb-demo',
        namespace_epoch=3,
        window_name='main',
        ensure_agent_runtime_fn=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('should not relaunch')),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: '%7',
        same_tmux_socket_path_fn=lambda left, right: left == right,
        tmux_pane_evidence_resolver=lambda pane_id: pytest.fail('warm reuse must not query tmux'),
    )
    assert runtime_service.attach_calls[-1]['runtime_pid'] is None

    # 2. Provider already reporting runtime_pid skips tmux evidence.
    runtime_service = _RuntimeService()
    pid_binding = _binding(
        provider='omp',
        runtime_ref='tmux:%7',
        pane_id='%7',
        active_pane_id='%7',
        runtime_pid=777,
        ccb_session_id='ccb-agent1-launch2',
    )
    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=False),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='omp', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=None,
        raw_binding=None,
        stale_binding=False,
        assigned_pane_id='%7',
        style_index=0,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        tmux_session_name='ccb-demo',
        namespace_epoch=3,
        window_name='main',
        ensure_agent_runtime_fn=lambda *args, **kwargs: RuntimeLaunchResult(
            launched=True,
            binding=pid_binding,
        ),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: '%7',
        same_tmux_socket_path_fn=lambda left, right: left == right,
        tmux_pane_evidence_resolver=lambda pane_id: pytest.fail('binding already supplied a PID'),
    )
    assert execution.agent_result.runtime_pid == 777

    # 3. Herdr path stays unchanged and ignores tmux evidence resolver.
    runtime_service = _RuntimeService()
    herdr_binding = _binding(
        provider='codex',
        runtime_ref='herdr:w1:p3',
        terminal='herdr',
        tmux_socket_name=None,
        tmux_socket_path=None,
        pane_id='w1:p3',
        active_pane_id='w1:p3',
        runtime_pid=None,
        ccb_session_id='ccb-agent1-herdr',
    )
    herdr_execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=False),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=None,
        raw_binding=None,
        stale_binding=False,
        assigned_pane_id='w1:p3',
        assigned_pane_ref={'backend_impl': 'herdr', 'pane_id': 'w1:p3', 'session_name': 'ccb-herdr'},
        style_index=0,
        project_id='proj-1',
        tmux_socket_path=None,
        namespace_backend_impl='herdr',
        namespace_epoch=1,
        ensure_agent_runtime_fn=lambda *args, **kwargs: RuntimeLaunchResult(
            launched=True,
            binding=herdr_binding,
        ),
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: 'w1:p3',
        same_tmux_socket_path_fn=lambda left, right: left == right,
        pane_runtime_pid_resolver=lambda pane_id: 9012 if pane_id == 'w1:p3' else None,
        tmux_pane_evidence_resolver=lambda pane_id: pytest.fail('herdr must not query tmux'),
    )
    assert herdr_execution.agent_result.runtime_pid == 9012


def test_start_flow_tmux_pane_evidence_query_checks_socket_and_settles_launch_shell() -> None:
    from ccbd.start_flow_runtime.service import _best_effort_query_tmux_pane_evidence

    # Stale / mismatched socket fails closed without calling inspector.
    stale_backend = SimpleNamespace(_socket_path='/tmp/stale.sock')
    assert (
        _best_effort_query_tmux_pane_evidence(
            stale_backend,
            tmux_socket_path='/tmp/current.sock',
            inspect_project_namespace_pane_fn=lambda *args, **kwargs: pytest.fail('socket mismatch'),
            pane_id='%7',
        )
        is None
    )

    # Launch shell settling into provider binary resolves cleanly within bounded retries.
    bound_backend = SimpleNamespace(_socket_path='/tmp/current.sock')
    sequence = iter([
        _tmux_pane_record(pane_pid=42010, pane_current_command='bash'),
        _tmux_pane_record(pane_pid=42010, pane_current_command='python3'),
        _tmux_pane_record(pane_pid=42010, pane_current_command='node'),
    ])
    sleeps: list[float] = []
    settled = _best_effort_query_tmux_pane_evidence(
        bound_backend,
        tmux_socket_path='/tmp/current.sock',
        inspect_project_namespace_pane_fn=lambda backend, pane_id, **kwargs: next(sequence),
        pane_id='%7',
        sleep_fn=sleeps.append,
        max_settle_attempts=3,
        settle_interval_s=0.05,
    )
    assert settled is not None
    assert settled.pane_pid == 42010
    assert settled.pane_current_command == 'node'
    assert sleeps == [0.05, 0.05]

    # Persistent shell stops after bounded retries and still reports shell (rejected by caller).
    shell_sleeps: list[float] = []
    stuck = _best_effort_query_tmux_pane_evidence(
        bound_backend,
        tmux_socket_path='/tmp/current.sock',
        inspect_project_namespace_pane_fn=lambda backend, pane_id, **kwargs: _tmux_pane_record(
            pane_pid=42010,
            pane_current_command='bash',
        ),
        pane_id='%7',
        sleep_fn=shell_sleeps.append,
        max_settle_attempts=2,
        settle_interval_s=0.05,
    )
    assert stuck is not None
    assert stuck.pane_current_command == 'bash'
    assert shell_sleeps == [0.05, 0.05]


# --- the settled-worker gate behind a start-flow launch ----------------------------------------


def _gate_launch_kwargs(binding=None, *, stale_binding=False):
    return dict(
        context=object(),
        command=SimpleNamespace(restore=True),
        spec=SimpleNamespace(name='agent1', provider='codex'),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=binding,
        raw_binding=None,
        stale_binding=stale_binding,
        assigned_pane_id='%7',
        style_index=0,
        tmux_socket_path='/tmp/ccb.sock',
        launch_binding_hint_fn=lambda **kwargs: None,
    )


def _gate_runtime_service(**extra):
    runtime_service = _RuntimeService()
    runtime_service._layout = object()
    for name, value in extra.items():
        setattr(runtime_service, name, value)
    return runtime_service


def test_launch_or_reuse_gates_a_fresh_launch_and_not_a_reuse():
    launched_binding = _binding()
    gated, direct, reuse_attempts = [], [], []

    def ensure_inside_gate(*args, **kwargs):
        gated.append(args)
        return RuntimeLaunchResult(launched=True, binding=launched_binding)

    def ensure_for_reuse(*args, **kwargs):
        reuse_attempts.append(args)
        return RuntimeLaunchResult(launched=True, binding=launched_binding)

    def gate(agent_name, launch):
        assert agent_name == 'agent1' and callable(launch)
        return launch()

    binding, action, _timings = agent_runtime_binding_module.launch_or_reuse_binding(
        **_gate_launch_kwargs(),
        ensure_agent_runtime_fn=ensure_inside_gate,
        worker_gate_fn=gate,
    )

    assert binding is launched_binding and action == 'launched'
    assert len(gated) == 1 and direct == []

    binding, action, timings = agent_runtime_binding_module.launch_or_reuse_binding(
        **_gate_launch_kwargs(binding=_binding()),
        ensure_agent_runtime_fn=ensure_for_reuse,
        worker_gate_fn=gate,
    )

    # A warm reuse never launches and never gates: exact reuse stays a no-change operation.
    assert action == 'attached' and timings == {}
    assert reuse_attempts == [] and len(gated) == 1


def test_launch_or_reuse_propagates_a_refused_worker():
    from ccbd.worker_lifecycle import WorkerBusy

    def refusing_gate(agent_name, launch):
        del agent_name, launch
        raise WorkerBusy('checkpoint_owner_changed')

    with pytest.raises(WorkerBusy, match='checkpoint_owner_changed'):
        agent_runtime_binding_module.launch_or_reuse_binding(
            **_gate_launch_kwargs(stale_binding=True),
            ensure_agent_runtime_fn=lambda *args, **kwargs: pytest.fail('must not launch past a refused worker'),
            worker_gate_fn=refusing_gate,
        )


def test_worker_launch_gate_skips_herdr_and_unfenced_services():
    service = SimpleNamespace(_layout=object(), _registry=object())
    assert agent_runtime_module._worker_launch_gate(
        service, namespace_backend_impl='herdr', assigned_pane_ref=None) is None
    assert agent_runtime_module._worker_launch_gate(
        service, namespace_backend_impl='tmux', assigned_pane_ref={'backend_impl': 'herdr'}) is None
    assert agent_runtime_module._worker_launch_gate(
        SimpleNamespace(_registry=object()), namespace_backend_impl='tmux', assigned_pane_ref=None) is None
    assert callable(agent_runtime_module._worker_launch_gate(
        service, namespace_backend_impl='tmux', assigned_pane_ref=None))


def test_worker_launch_gate_runs_the_launch_behind_launch_past_worker(monkeypatch):
    from ccbd import worker_lifecycle as wl_module

    sources, gated = [], []
    launched = RuntimeLaunchResult(launched=True, binding=_binding())

    def fake_source_for(layout, registry):
        sources.append((layout, registry))
        return SimpleNamespace(marker='source')

    def fake_launch_past_worker(source, agent_name, launch):
        gated.append((source, agent_name))
        return launch()

    monkeypatch.setattr(wl_module, 'source_for', fake_source_for)
    monkeypatch.setattr(wl_module, 'launch_past_worker', fake_launch_past_worker)

    layout, registry = object(), object()
    gate = agent_runtime_module._worker_launch_gate(
        SimpleNamespace(_layout=layout, _registry=registry),
        namespace_backend_impl='tmux', assigned_pane_ref=None,
    )

    ensure_calls = []
    result = gate('agent1', lambda: ensure_calls.append(True) or launched)

    assert result is launched and ensure_calls == [True]
    assert sources == [(layout, registry)]
    assert gated and gated[0][0].marker == 'source' and gated[0][1] == 'agent1'


def test_worker_launch_gate_hands_the_fresh_start_proof_to_launch_past_worker(monkeypatch):
    from ccbd import worker_lifecycle as wl_module

    gated = []
    monkeypatch.setattr(wl_module, 'source_for', lambda layout, registry: 'source')
    monkeypatch.setattr(
        wl_module, 'launch_past_worker',
        lambda source, agent_name, launch, **kwargs: gated.append((source, agent_name, kwargs)) or launch(),
    )
    gate = agent_runtime_module._worker_launch_gate(
        SimpleNamespace(_layout=object(), _registry=object()),
        namespace_backend_impl='tmux', assigned_pane_ref=None,
        placeholder_fn=lambda agent_name: ('proof', agent_name),
    )

    assert gate('agent1', lambda: 'launched') == 'launched'
    assert gated == [('source', 'agent1', {'placeholder': ('proof', 'agent1')})]


def test_start_agent_runtime_launches_inside_the_worker_gate(monkeypatch):
    from ccbd import worker_lifecycle as wl_module

    gate_calls, ensure_calls = [], []
    launched_binding = _binding()

    def fake_launch_past_worker(source, agent_name, launch):
        gate_calls.append(agent_name)
        return launch()

    monkeypatch.setattr(wl_module, 'source_for', lambda layout, registry: object())
    monkeypatch.setattr(wl_module, 'launch_past_worker', fake_launch_past_worker)

    def ensure(*args, **kwargs):
        del args
        assert gate_calls == ['agent1']  # the launch runs only inside the settled gate
        ensure_calls.append(kwargs)
        return RuntimeLaunchResult(launched=True, binding=launched_binding)

    runtime_service = _gate_runtime_service(
        attach=lambda **kwargs: SimpleNamespace(
            agent_name=kwargs['agent_name'],
            runtime_ref=kwargs['runtime_ref'],
            session_ref=kwargs['session_ref'],
            lifecycle_state=kwargs['lifecycle_state'],
            desired_state=None,
            reconcile_state=None,
            binding_source=SimpleNamespace(value=kwargs['binding_source']),
            provider='codex',
            terminal_backend=kwargs['terminal_backend'],
            tmux_socket_name=kwargs['tmux_socket_name'],
            tmux_socket_path=kwargs['tmux_socket_path'],
            tmux_window_name=kwargs['tmux_window_name'],
            tmux_window_id=kwargs['tmux_window_id'],
            pane_id=kwargs['pane_id'],
            active_pane_id=kwargs['active_pane_id'],
            pane_state=kwargs['pane_state'],
            runtime_pid=kwargs['runtime_pid'],
            runtime_root=kwargs['runtime_root'],
            runtime_generation=kwargs.get('binding_generation', 1),
            daemon_generation=7,
            started_at='2026-04-21T00:00:00Z',
            last_seen_at='2026-04-21T00:00:01Z',
        ),
    )

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=True),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(name='agent1', provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=None,
        raw_binding=None,
        stale_binding=False,
        assigned_pane_id='%7',
        style_index=0,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=1,
        ensure_agent_runtime_fn=ensure,
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: '%7',
        same_tmux_socket_path_fn=lambda left, right: left == right,
    )

    assert gate_calls == ['agent1'] and len(ensure_calls) == 1
    assert execution.agent_result.timings_ms is not None


def test_start_agent_runtime_reuse_never_gates(monkeypatch):
    from ccbd import worker_lifecycle as wl_module

    def fail_launch_past_worker(*args, **kwargs):
        pytest.fail('a warm reuse must not gate or settle any worker')

    monkeypatch.setattr(wl_module, 'launch_past_worker', fail_launch_past_worker)

    ensure_calls, attach_calls = [], []

    def ensure(*args, **kwargs):
        del args
        ensure_calls.append(kwargs)
        pytest.fail('a warm reuse must not launch')

    runtime_service = _gate_runtime_service(
        attach=lambda **kwargs: attach_calls.append(kwargs) or _RuntimeService().attach(**kwargs),
    )

    execution = start_agent_runtime(
        context=object(),
        command=SimpleNamespace(restore=True),
        runtime_service=runtime_service,
        agent_name='agent1',
        spec=SimpleNamespace(name='agent1', provider='codex', runtime_mode=SimpleNamespace(value='pane-backed')),
        plan=SimpleNamespace(workspace_path='/tmp/ws'),
        binding=_binding(),
        raw_binding=None,
        stale_binding=False,
        assigned_pane_id='%5',
        style_index=0,
        project_id='proj-1',
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=1,
        ensure_agent_runtime_fn=ensure,
        launch_binding_hint_fn=lambda **kwargs: None,
        relabel_project_namespace_pane_fn=lambda **kwargs: '%5',
        same_tmux_socket_path_fn=lambda left, right: left == right,
    )

    assert ensure_calls == []
    assert execution.agent_result.timings_ms is not None
