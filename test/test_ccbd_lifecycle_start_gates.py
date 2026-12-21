from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agents.config_loader import load_project_config
from agents.models import AgentRuntime, AgentState, AgentValidationError
from ccbd.api_models import JobStatus, TargetKind
from ccbd.app import CcbdApp
from ccbd.reload_drain import DrainIntent, DrainQueue, DrainQueueStore
from ccbd.services.dispatcher_runtime.lifecycle_start_runtime.models import QueuedTargetSlot
from ccbd.services.dispatcher_runtime.lifecycle_start_runtime.queue import _inspect_draft, _still_ready
from ccbd.services.dispatcher_runtime.lifecycle_start_runtime.recovery import (
    agent_is_draining,
    dispatch_suspended,
    iter_runnable_agent_slots,
    refresh_slot_runtime_for_start,
    runtime_binding_actionable,
)
from ccbd.services.lifecycle import CcbdLifecycleStore, build_lifecycle
from ccbd.services.project_namespace_runtime.ensure_state import _root_pane_is_topology_slot
from ccbd.services.project_namespace_runtime.topology_plan import build_namespace_topology_plan
from ccbd.services.runtime_runtime.restore_runtime import ensure_runtime_ready
from ccbd.start_flow_runtime.binding import relabel_project_namespace_pane
from ccbd.start_flow_runtime.service_tmux import (
    preallocated_topology_for_background_mount,
    tmux_layout_for_start,
)
from cli.services.provider_binding import AgentBinding
from cli.services.runtime_launch import RuntimeLaunchResult
from mailbox_kernel import InboundEventType
from project.resolver import bootstrap_project
from storage.paths import PathLayout


NOW = '2026-09-20T00:00:00Z'


def _runtime(state=AgentState.IDLE, *, runtime_ref='tmux:%1', backend_type='pane-backed', **updates):
    return replace(
        AgentRuntime(
            agent_name='codex',
            state=state,
            pid=101,
            started_at=NOW,
            last_seen_at=NOW,
            runtime_ref=runtime_ref,
            session_ref='session-1',
            workspace_path='/ws/codex',
            project_id='proj-1',
            backend_type=backend_type,
            queue_depth=0,
            socket_path=None,
            health='healthy',
        ),
        **updates,
    )


def _readiness(*, runtime, restore_state=None, runtime_mode='pane-backed'):
    attached: list[dict] = []
    registry = SimpleNamespace(
        spec_for=lambda name: SimpleNamespace(name=name, runtime_mode=SimpleNamespace(value=runtime_mode)),
        get=lambda name: runtime,
    )
    store = SimpleNamespace(load=lambda name: restore_state, save=lambda *args: None)

    def ensure():
        return ensure_runtime_ready(
            layout=SimpleNamespace(workspace_path=lambda name: '/ws/codex'),
            registry=registry,
            restore_store=store,
            attach_runtime_fn=lambda **kwargs: attached.append(kwargs) or _runtime(),
            restore_runtime_fn=lambda name: None,
            clock=lambda: NOW,
            agent_name='codex',
        )

    return ensure, attached


# ---------------------------------------------------------------- readiness


@pytest.mark.parametrize('state', [AgentState.FAILED, AgentState.STOPPING])
def test_readiness_never_turns_failed_or_stopping_runtime_idle(state) -> None:
    ensure, attached = _readiness(runtime=_runtime(state, health='start-failed'), restore_state=object())

    with pytest.raises(AgentValidationError, match=f'runtime is {state.value}'):
        ensure()
    assert attached == []


def test_readiness_keeps_intentionally_stopped_runtime_stopped() -> None:
    ensure, attached = _readiness(runtime=_runtime(AgentState.STOPPED, desired_state='stopped'))

    with pytest.raises(AgentValidationError, match='stopped by request'):
        ensure()
    assert attached == []


def test_readiness_never_invents_binding_for_bindingless_pane_runtime() -> None:
    ensure, attached = _readiness(runtime=_runtime(AgentState.STOPPED, runtime_ref=None, desired_state='mounted'), restore_state=object())

    with pytest.raises(AgentValidationError, match='no actionable binding'):
        ensure()
    assert attached == []


def test_readiness_does_not_synthesize_pane_runtime_from_restore_state_alone() -> None:
    ensure, attached = _readiness(runtime=None, restore_state=object())

    with pytest.raises(AgentValidationError, match='no runtime binding'):
        ensure()
    assert attached == []


def test_readiness_synthesizes_headless_runtime_without_pane_binding() -> None:
    ensure, attached = _readiness(runtime=None, restore_state=object(), runtime_mode='headless')

    ensure()

    assert attached[0]['health'] == 'restored'


def test_readiness_reattaches_stopped_runtime_that_kept_its_binding() -> None:
    ensure, attached = _readiness(runtime=_runtime(AgentState.STOPPED, desired_state='mounted'))

    ensure()

    assert attached[0]['health'] == 'healthy'


# ------------------------------------------------------------------- slots


def test_runtime_binding_actionable_requires_pane_ref_unless_headless() -> None:
    assert runtime_binding_actionable(None) is False
    assert runtime_binding_actionable(_runtime(runtime_ref=None, backend_type='headless')) is True
    assert runtime_binding_actionable(_runtime(runtime_ref=None)) is False
    assert runtime_binding_actionable(_runtime()) is True


def test_slot_start_never_claims_for_bindingless_runtime() -> None:
    slot = QueuedTargetSlot(target_kind=TargetKind.AGENT, target_name='codex', runtime=_runtime(runtime_ref=None))

    assert refresh_slot_runtime_for_start(SimpleNamespace(), slot) is None


def test_slot_start_keeps_bindingless_headless_runtime() -> None:
    runtime = _runtime(runtime_ref=None, backend_type='headless')
    slot = QueuedTargetSlot(target_kind=TargetKind.AGENT, target_name='codex', runtime=runtime)

    assert refresh_slot_runtime_for_start(SimpleNamespace(), slot) is slot


def _recovery_dispatcher(layout=None, *, dispatch_disabled=False):
    calls: list[str] = []
    dispatcher = SimpleNamespace(
        _layout=layout,
        _registry=SimpleNamespace(
            spec_for=lambda name: SimpleNamespace(provider='codex', dispatch_disabled=dispatch_disabled),
            get=lambda name: None,
        ),
        _runtime_service=SimpleNamespace(ensure_ready=lambda name: calls.append(name) or _runtime()),
        _config=SimpleNamespace(agents=('codex',)),
        _state=SimpleNamespace(active_job=lambda name: None, queue_depth=lambda name: 1),
    )
    return dispatcher, calls


def _enqueue_drain(layout: PathLayout) -> None:
    queue = DrainQueue.empty().enqueue(
        DrainIntent(intent_id='drain_1', intent_kind='replace', agent_name='codex', created_at_s=0.0),
        now_s=1.0,
    ).queue
    DrainQueueStore(layout).save(queue)


def _save_stopping_lifecycle(layout: PathLayout) -> None:
    CcbdLifecycleStore(layout).save(
        build_lifecycle(
            project_id='proj-1',
            occurred_at=NOW,
            desired_state='stopped',
            phase='stopping',
            generation=1,
            shutdown_intent='stop_all',
        )
    )


def test_slot_start_skips_dispatch_disabled_agent_without_recovery() -> None:
    dispatcher, calls = _recovery_dispatcher(dispatch_disabled=True)
    slot = QueuedTargetSlot(target_kind=TargetKind.AGENT, target_name='codex', runtime=None)

    assert refresh_slot_runtime_for_start(dispatcher, slot) is None
    assert list(iter_runnable_agent_slots(dispatcher)) == []
    assert calls == []


def test_slot_start_respects_active_drain_without_recovery(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo-drain')
    _enqueue_drain(layout)
    dispatcher, calls = _recovery_dispatcher(layout)
    slot = QueuedTargetSlot(target_kind=TargetKind.AGENT, target_name='codex', runtime=None)

    assert agent_is_draining(dispatcher, 'codex') is True
    assert refresh_slot_runtime_for_start(dispatcher, slot) is None
    assert calls == []


def test_slot_start_recovers_missing_runtime_when_no_drain_is_active(tmp_path: Path) -> None:
    dispatcher, calls = _recovery_dispatcher(PathLayout(tmp_path / 'repo-no-drain'))
    slot = QueuedTargetSlot(target_kind=TargetKind.AGENT, target_name='codex', runtime=None)

    refreshed = refresh_slot_runtime_for_start(dispatcher, slot)

    assert refreshed is not None and refreshed.runtime is not None
    assert calls == ['codex']


def test_runnable_slots_are_suspended_while_lifecycle_is_stopping(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo-stopping')
    _save_stopping_lifecycle(layout)
    dispatcher, calls = _recovery_dispatcher(layout)
    dispatcher._registry.get = lambda name: _runtime()

    assert dispatch_suspended(dispatcher) is True
    assert list(iter_runnable_agent_slots(dispatcher)) == []


def test_dispatch_suspension_prefers_explicit_dispatcher_hook(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo-hook')
    _save_stopping_lifecycle(layout)
    hooked = SimpleNamespace(_dispatch_suspended_fn=lambda: False, _layout=layout)

    assert dispatch_suspended(hooked) is False
    assert dispatch_suspended(SimpleNamespace(_layout=layout)) is True


# ------------------------------------------------- post-draft rechecks


def _draft_allows_start(dispatcher, job, slot):
    return _still_ready(dispatcher, job, slot, _inspect_draft(dispatcher, job, slot))


class _QueueState:
    def target_for_job(self, job_id):
        return None

    def queued_items_for(self, target_kind, target_name):
        return ('job_1',)

    def active_job_for(self, target_kind, target_name):
        return None

    def remember_job(self, *args):
        return None


def _job():
    return SimpleNamespace(
        job_id='job_1',
        agent_name='codex',
        target_kind=TargetKind.AGENT,
        target_name='codex',
        provider='codex',
        workspace_path='/ws/codex',
        status=JobStatus.ACCEPTED,
        cancel_requested_at=None,
        provider_options={},
        request=SimpleNamespace(message_type='ask'),
    )


def _draft_harness(layout=None):
    state = {
        'runtime': _runtime(),
        'job': _job(),
        'head': SimpleNamespace(
            inbound_event_id='iev_1',
            event_type=InboundEventType.TASK_REQUEST,
            payload_ref='job:job_1',
        ),
        'on_draft': lambda: None,
        'draft_calls': 0,
    }

    def draft(job, *, runtime_context):
        state['draft_calls'] += 1
        state['on_draft']()
        return True

    dispatcher = SimpleNamespace(
        _execution_service=SimpleNamespace(draft_allows_start=draft),
        _message_bureau=SimpleNamespace(),
        _message_bureau_control=SimpleNamespace(
            _mailbox_kernel=SimpleNamespace(head_pending_event=lambda name: state['head'])
        ),
        _job_store=SimpleNamespace(
            get_latest=lambda agent, job_id: state['job'],
            get_latest_target=lambda kind, name, job_id: state['job'],
        ),
        _registry=SimpleNamespace(
            get=lambda name: state['runtime'],
            spec_for=lambda name: SimpleNamespace(provider='codex', dispatch_disabled=False),
        ),
        _config=SimpleNamespace(agents=('codex',)),
        _layout=layout,
        _state=_QueueState(),
    )
    slot = QueuedTargetSlot(target_kind=TargetKind.AGENT, target_name='codex', runtime=state['runtime'])
    return dispatcher, slot, state


def test_draft_allows_start_when_nothing_changed() -> None:
    dispatcher, slot, state = _draft_harness()

    assert _draft_allows_start(dispatcher, state['job'], slot) is True
    assert state['draft_calls'] == 1


def test_disappeared_or_wrong_kind_head_cannot_start() -> None:
    dispatcher, slot, state = _draft_harness()
    state['head'].event_type = InboundEventType.TASK_REPLY
    state['head'].payload_ref = 'reply:other delivery:job_1'
    assert not _draft_allows_start(dispatcher, state['job'], slot)
    state['head'] = None
    assert not _draft_allows_start(dispatcher, state['job'], slot)
    assert state['draft_calls'] == 0


def test_draft_allows_start_rejects_head_payload_naming_another_job() -> None:
    dispatcher, slot, state = _draft_harness()
    state['head'].payload_ref = 'job:job_other'

    assert _draft_allows_start(dispatcher, state['job'], slot) is False
    assert state['draft_calls'] == 0


def test_draft_allows_start_rejects_job_with_pending_cancellation() -> None:
    dispatcher, slot, state = _draft_harness()
    state['job'].cancel_requested_at = NOW

    assert _draft_allows_start(dispatcher, state['job'], slot) is False
    assert state['draft_calls'] == 0


def test_draft_allows_start_rechecks_head_event_after_draft() -> None:
    dispatcher, slot, state = _draft_harness()
    state['on_draft'] = lambda: setattr(state['head'], 'inbound_event_id', 'iev_2')

    assert _draft_allows_start(dispatcher, state['job'], slot) is False
    assert state['draft_calls'] == 1


def test_draft_allows_start_rechecks_runtime_generation_after_draft() -> None:
    dispatcher, slot, state = _draft_harness()
    state['on_draft'] = lambda: state.update(
        runtime=replace(state['runtime'], binding_generation=2, runtime_generation=2)
    )

    assert _draft_allows_start(dispatcher, state['job'], slot) is False


def test_draft_allows_start_rechecks_runtime_binding_after_draft() -> None:
    dispatcher, slot, state = _draft_harness()
    state['on_draft'] = lambda: state.update(runtime=_runtime(runtime_ref='tmux:%9'))

    assert _draft_allows_start(dispatcher, state['job'], slot) is False


def test_draft_allows_start_rechecks_dispatch_disabled_after_draft() -> None:
    dispatcher, slot, state = _draft_harness()
    state['on_draft'] = lambda: setattr(
        dispatcher._registry, 'spec_for', lambda name: SimpleNamespace(dispatch_disabled=True)
    )

    assert _draft_allows_start(dispatcher, state['job'], slot) is False


def test_draft_allows_start_rechecks_drain_after_draft(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo-drain-during-draft')
    dispatcher, slot, state = _draft_harness(layout)
    state['on_draft'] = lambda: _enqueue_drain(layout)

    assert _draft_allows_start(dispatcher, state['job'], slot) is False


def test_draft_allows_start_rechecks_stop_intent_after_draft(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / 'repo-stop-during-draft')
    dispatcher, slot, state = _draft_harness(layout)
    state['on_draft'] = lambda: _save_stopping_lifecycle(layout)

    assert _draft_allows_start(dispatcher, state['job'], slot) is False


# ------------------------------------------- policy mount topology pane


class _SnapshotBackend:
    def __init__(self, *, socket_path: str | None = None, lines=()):
        self.socket_path = socket_path
        self._lines = tuple(lines)

    def _tmux_run(self, args, *, capture=False, check=False, input_bytes=None, timeout=None):
        del capture, check, input_bytes, timeout
        if args[:3] == ['list-panes', '-a', '-F']:
            return SimpleNamespace(returncode=0, stdout=''.join(f'{line}\n' for line in self._lines))
        if args[:2] == ['list-panes', '-t'] and args[-1] == '#{pane_id}':
            return SimpleNamespace(returncode=0, stdout='%0\n')
        raise AssertionError(f'unexpected tmux args: {args}')

    def set_pane_title(self, pane_id, title) -> None:
        del pane_id, title

    def set_pane_user_option(self, pane_id, name, value) -> None:
        del pane_id, name, value


class _DescribeBackend(_SnapshotBackend):
    def __init__(self, described):
        super().__init__()
        self._described = described

    def _tmux_run(self, args, **kwargs):
        if args[:3] == ['display-message', '-p', '-t']:
            return SimpleNamespace(returncode=0, stdout=self._described)
        return super()._tmux_run(args, **kwargs)


def _pane_line(pane_id, *, role, slot, session='ccb-proj', window='main', epoch='3', project='proj-1'):
    return '\t'.join(
        (
            pane_id,
            session,
            '@1',
            window,
            '0',
            role,
            slot,
            window,
            '',
            '',
            project,
            'ccbd',
            epoch,
            slot,
            slot,
            '',
            '',
            '',
            '',
            '120',
            '80',
        )
    )


def _topology_config(tmp_path: Path):
    project_root = tmp_path / 'repo-topology'
    (project_root / '.ccb').mkdir(parents=True)
    (project_root / '.ccb' / 'ccb.config').write_text(
        'version = 2\nentry_window = "main"\n\n[windows]\nmain = "demo:codex"\n',
        encoding='utf-8',
    )
    return project_root, load_project_config(project_root).config, PathLayout(project_root)


def test_background_layout_uses_exact_preallocated_pane_without_interactive_layout() -> None:
    actions: list[str] = []
    layout = tmux_layout_for_start(
        SimpleNamespace(set_tmux_ui_active_fn=lambda active: pytest.fail('background mount drove tmux ui')),
        SimpleNamespace(),
        config=SimpleNamespace(),
        prepared_agents=(SimpleNamespace(agent_name='demo', binding=None),),
        interactive_tmux_layout=False,
        tmux_backend=None,
        root_pane_id=None,
        namespace_agent_panes={'demo': ' %5 ', 'other': '%6'},
        actions_taken=actions,
    )

    assert layout.agent_panes == {'demo': '%5'}
    assert layout.cmd_pane_id is None
    assert actions == ['use_namespace_topology:demo']


def test_background_layout_without_preallocated_pane_keeps_legacy_behavior() -> None:
    actions: list[str] = []
    layout = tmux_layout_for_start(
        SimpleNamespace(set_tmux_ui_active_fn=lambda active: None),
        SimpleNamespace(),
        config=SimpleNamespace(),
        prepared_agents=(SimpleNamespace(agent_name='demo', binding=None),),
        interactive_tmux_layout=False,
        tmux_backend=None,
        root_pane_id=None,
        namespace_agent_panes={},
        actions_taken=actions,
    )

    assert layout.agent_panes == {}
    assert actions == []


def test_background_mount_rediscovers_exact_preallocated_topology_pane(tmp_path: Path) -> None:
    project_root, config, paths = _topology_config(tmp_path)
    window = build_namespace_topology_plan(config).windows[0]
    agent = window.agent_names[0]
    backend = _SnapshotBackend(
        lines=(
            _pane_line('%5', role='agent', slot=agent, window=window.name),
            _pane_line('%7', role='cmd', slot='cmd', window=window.name),
            _pane_line('%77', role='agent', slot='other_agent', window=window.name),
        )
    )

    panes, records = preallocated_topology_for_background_mount(
        tmux_backend=backend,
        tmux_socket_path='/tmp/ccb.sock',
        tmux_session_name='ccb-proj',
        project_id='proj-1',
        project_root=project_root,
        namespace_epoch=3,
        config=config,
        paths=paths,
        targets=(agent,),
        namespace_agent_panes={},
        namespace_pane_records={},
    )

    assert panes == {agent: '%5'}
    assert set(records) == {'%5', '%7', '%77'}


def test_background_mount_never_guesses_between_duplicate_slots_or_foreign_epochs(tmp_path: Path) -> None:
    project_root, config, paths = _topology_config(tmp_path)
    window = build_namespace_topology_plan(config).windows[0]
    agent = window.agent_names[0]
    backend = _SnapshotBackend(
        lines=(
            _pane_line('%5', role='agent', slot=agent, window=window.name),
            _pane_line('%6', role='agent', slot=agent, window=window.name),
            _pane_line('%8', role='agent', slot=agent, window=window.name, epoch='2'),
        )
    )

    panes, records = preallocated_topology_for_background_mount(
        tmux_backend=backend,
        tmux_socket_path='/tmp/ccb.sock',
        tmux_session_name='ccb-proj',
        project_id='proj-1',
        project_root=project_root,
        namespace_epoch=3,
        config=config,
        paths=paths,
        targets=(agent,),
        namespace_agent_panes={},
        namespace_pane_records={},
    )

    assert panes == {}
    assert records == {}


def test_background_mount_without_tmux_namespace_keeps_controller_assignment() -> None:
    panes, records = preallocated_topology_for_background_mount(
        tmux_backend=None,
        tmux_socket_path='',
        tmux_session_name='ccb-herdr',
        project_id='proj-1',
        project_root='/repo',
        namespace_epoch=3,
        config=None,
        paths=None,
        targets=('demo',),
        namespace_agent_panes={'demo': 'w1:p1'},
        namespace_pane_records={},
    )

    assert panes == {'demo': 'w1:p1'}
    assert records == {}


def test_relabel_only_targets_the_exact_assigned_pane() -> None:
    calls: list[str] = []
    deps = SimpleNamespace(
        binding_pane_id_fn=lambda binding: binding.pane_id,
        relabel_project_namespace_pane_impl=lambda **kwargs: calls.append(kwargs['binding'].pane_id)
        or kwargs['binding'].pane_id,
        tmux_backend_cls=None,
        same_tmux_socket_path_fn=None,
        apply_ccb_pane_identity_fn=None,
    )
    kwargs = dict(
        agent_name='demo',
        project_id='proj-1',
        style_index=0,
        tmux_socket_path='/tmp/ccb.sock',
        namespace_epoch=3,
        window_name='main',
    )

    assert relabel_project_namespace_pane(
        deps, binding=SimpleNamespace(pane_id='%77'), assigned_pane_id='%5', **kwargs
    ) is None
    assert calls == []
    assert relabel_project_namespace_pane(
        deps, binding=SimpleNamespace(pane_id='%5'), assigned_pane_id='%5', **kwargs
    ) == '%5'
    assert relabel_project_namespace_pane(deps, binding=SimpleNamespace(pane_id='%77'), **kwargs) == '%77'
    assert calls == ['%5', '%77']


def test_topology_less_ensure_never_relabels_topology_root_pane_as_cmd() -> None:
    sidebar = _DescribeBackend(_pane_line('%0', role='sidebar', slot='sidebar:main'))
    agent = _DescribeBackend(_pane_line('%0', role='agent', slot='demo'))
    cmd = _DescribeBackend(_pane_line('%0', role='cmd', slot='cmd'))
    foreign = _DescribeBackend(_pane_line('%0', role='agent', slot='demo', project='proj-other'))

    assert _root_pane_is_topology_slot(sidebar, '%0', project_id='proj-1') is True
    assert _root_pane_is_topology_slot(agent, '%0', project_id='proj-1') is True
    assert _root_pane_is_topology_slot(cmd, '%0', project_id='proj-1') is False
    assert _root_pane_is_topology_slot(foreign, '%0', project_id='proj-1') is False
    assert _root_pane_is_topology_slot(_DescribeBackend(''), '%0', project_id='proj-1') is False


def _policy_mount_app(tmp_path: Path, monkeypatch):
    project_root = tmp_path / 'repo-policy-mount'
    (project_root / '.ccb').mkdir(parents=True)
    (project_root / '.ccb' / 'ccb.config').write_text('cmd; demo:codex\n', encoding='utf-8')
    bootstrap_project(project_root)
    app = CcbdApp(project_root)
    epoch = 3
    monkeypatch.setattr(
        app.project_namespace,
        'ensure',
        lambda: SimpleNamespace(
            tmux_socket_path=str(app.paths.ccbd_tmux_socket_path),
            tmux_session_name=app.paths.ccbd_tmux_session_name,
            namespace_epoch=epoch,
        ),
    )
    window = build_namespace_topology_plan(app.config).windows[0]
    session = app.paths.ccbd_tmux_session_name
    backend = _SnapshotBackend(
        lines=(
            _pane_line('%5', role='agent', slot='demo', session=session, window=window.name, epoch=str(epoch), project=app.project_id),
            _pane_line('%77', role='', slot='', session=session, window=window.name, epoch=str(epoch), project=''),
        )
    )
    monkeypatch.setattr('ccbd.start_flow.TmuxBackend', lambda **kwargs: backend)
    monkeypatch.setattr(
        'ccbd.start_flow.set_tmux_ui_active',
        lambda active: pytest.fail('background mount must not drive tmux ui'),
    )
    monkeypatch.setattr(
        'ccbd.start_flow.prepare_tmux_start_layout',
        lambda *args, **kwargs: pytest.fail('background mount must not prepare a layout'),
    )
    monkeypatch.setattr(
        'ccbd.start_flow.cleanup_project_tmux_orphans_by_socket',
        lambda **kwargs: pytest.fail('background mount must not clean orphans'),
    )
    monkeypatch.setattr(
        'ccbd.start_flow.TmuxCleanupHistoryStore',
        lambda paths: SimpleNamespace(append=lambda event: None),
    )
    launched: list[dict] = []

    def launch(*args, **kwargs):
        launched.append({'hint': args[4], **kwargs})
        return RuntimeLaunchResult(
            launched=True,
            binding=AgentBinding(
                runtime_ref='tmux:%5',
                session_ref='session-5',
                provider='codex',
                runtime_root=str(app.paths.agent_provider_runtime_dir('demo', 'codex')),
                runtime_pid=5,
                session_file=str(project_root / '.ccb' / 'demo.session.json'),
                session_id='session-5',
                tmux_socket_name='sock-a',
                tmux_socket_path=str(app.paths.ccbd_tmux_socket_path),
                terminal='tmux',
                pane_id='%5',
                active_pane_id='%5',
                pane_title_marker='CCB-demo',
                pane_state='alive',
            ),
        )

    monkeypatch.setattr('ccbd.start_flow.ensure_agent_runtime', launch)
    relabeled: list[str] = []
    monkeypatch.setattr(
        'ccbd.start_flow.apply_ccb_pane_identity',
        lambda backend, pane_id, **kwargs: relabeled.append(pane_id),
    )
    return app, launched, relabeled


def _start_policy_mount(app):
    return app.runtime_supervisor.start(
        agent_names=('demo',),
        restore=False,
        auto_permission=False,
        cleanup_tmux_orphans=False,
        interactive_tmux_layout=False,
    )


def test_policy_mount_launches_into_exact_preallocated_topology_pane(tmp_path: Path, monkeypatch) -> None:
    app, launched, relabeled = _policy_mount_app(tmp_path, monkeypatch)
    monkeypatch.setattr('ccbd.start_flow.resolve_agent_binding', lambda **kwargs: None)

    summary = _start_policy_mount(app)

    assert 'use_namespace_topology:demo' in summary.actions_taken
    assert len(launched) == 1
    assert launched[0]['hint'] is None
    assert launched[0]['assigned_pane_id'] == '%5'
    assert relabeled == ['%5']
    assert app.registry.get('demo').pane_id == '%5'


def test_policy_mount_never_adopts_or_relabels_a_legacy_binding_pane(tmp_path: Path, monkeypatch) -> None:
    app, launched, relabeled = _policy_mount_app(tmp_path, monkeypatch)
    project_root = app.project_root
    monkeypatch.setattr(
        'ccbd.start_flow.resolve_agent_binding',
        lambda **kwargs: AgentBinding(
            runtime_ref='tmux:%77',
            session_ref='session-legacy',
            provider='codex',
            runtime_root=str(app.paths.agent_provider_runtime_dir('demo', 'codex')),
            runtime_pid=77,
            session_file=str(project_root / '.ccb' / 'demo-legacy.session.json'),
            session_id='session-legacy',
            tmux_socket_name='sock-a',
            tmux_socket_path=str(app.paths.ccbd_tmux_socket_path),
            terminal='tmux',
            pane_id='%77',
            active_pane_id='%77',
            pane_title_marker='CCB-demo',
            pane_state='alive',
        ),
    )

    summary = _start_policy_mount(app)

    assert 'use_namespace_topology:demo' in summary.actions_taken
    # The legacy pane is neither reused as the launch hint nor relabeled.
    assert launched[0]['hint'] is None
    assert launched[0]['assigned_pane_id'] == '%5'
    assert relabeled == ['%5']
    assert app.registry.get('demo').pane_id == '%5'
