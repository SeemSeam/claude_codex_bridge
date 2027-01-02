from __future__ import annotations

from io import StringIO
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

from agents.models import AgentState
from ccbd.app import CcbdApp
import ccbd.handlers.project_restart as project_restart
from ccbd.handlers.project_restart import build_project_restart_agent_handler
from ccbd.services.dispatcher_runtime.residency_runtime.workers import Blocked
from ccbd.socket_client import CcbdClient, CcbdClientError
from cli.models import ParsedRestartCommand
from cli.parser import CliParser, CliUsageError
from cli.phase2 import maybe_handle_phase2


class _Registry:
    def __init__(self, runtimes: dict[str, object]) -> None:
        self._runtimes = runtimes

    def get(self, agent_name: str):
        return self._runtimes.get(agent_name)


class _Dispatcher:
    def __init__(
        self,
        *,
        queue_agent: dict[str, object] | None = None,
        active_job_id: str | None = None,
        callback_edges: tuple[object, ...] = (),
    ) -> None:
        self._queue_agent = queue_agent or {
            'queue_depth': 0,
            'pending_reply_count': 0,
            'active_inbound_event_id': None,
        }
        self._state = SimpleNamespace(active_job=lambda agent_name: active_job_id)
        self._message_bureau = SimpleNamespace(pending_callback_edges=lambda: callback_edges)

    def queue(self, agent_name: str) -> dict[str, object]:
        return {'target': agent_name, 'agent': dict(self._queue_agent)}


def _runtime(*, state=AgentState.IDLE, queue_depth: int = 0, pane_id: str = '%1'):
    return SimpleNamespace(
        state=state,
        queue_depth=queue_depth,
        health='healthy',
        pane_id=pane_id,
        active_pane_id=pane_id,
        runtime_ref=f'tmux:{pane_id}',
        session_ref='session-1',
        runtime_pid=123,
        restart_count=0,
    )


def _app(*, runtimes: dict[str, object], dispatcher=None):
    return SimpleNamespace(
        config=SimpleNamespace(agents={'agent1': object(), 'agent2': object()}),
        registry=_Registry(runtimes),
        dispatcher=dispatcher or _Dispatcher(),
        start_maintenance_lock=threading.Lock(),
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def _wait_for_socket(path: Path, timeout: float = 3.0) -> None:
    deadline = time.time() + timeout
    last_error: str | None = None
    while time.time() < deadline:
        if path.exists():
            try:
                payload = CcbdClient(path, timeout_s=1.0).ping('ccbd')
                diagnostics = payload.get('diagnostics')
                stage = diagnostics.get('startup_stage') if isinstance(diagnostics, dict) else None
                if stage in {None, '', 'mounted'}:
                    return
                last_error = f'startup_stage={stage}'
            except CcbdClientError as exc:
                last_error = str(exc)
        time.sleep(0.05)
    raise AssertionError(f'timed out waiting for {path}; last_error={last_error!r}')


def test_restart_parser_accepts_single_agent_and_rejects_all() -> None:
    parser = CliParser()

    assert parser.parse(['restart', 'agent1']) == ParsedRestartCommand(project=None, agent_name='agent1')

    with pytest.raises(CliUsageError, match='restart all is not supported'):
        parser.parse(['restart', 'all'])
    with pytest.raises(CliUsageError, match='restart requires exactly one'):
        parser.parse(['restart', 'agent1', 'agent2'])


def test_phase2_restart_sends_request_and_renders_summary(monkeypatch, tmp_path: Path) -> None:
    import cli.phase2 as phase2_module

    fake_context = SimpleNamespace(project=SimpleNamespace(project_root=tmp_path, project_id='proj-restart'))
    calls: list[tuple[str, str]] = []

    monkeypatch.setattr(phase2_module, '_build_context', lambda command, cwd, out: fake_context)
    monkeypatch.setattr(phase2_module, 'ensure_bootstrap_project_config', lambda project_root: None)

    def _restart_agent(context, command):
        calls.append((context.project.project_id, command.agent_name))
        return {
            'restart_status': 'ok',
            'agent_name': command.agent_name,
            'restartable_agents': ['agent1', 'agent2'],
            'busy_gate': {
                'passed': True,
                'runtime_state': 'idle',
                'runtime_queue_depth': 0,
                'queue_depth': 0,
                'pending_reply_count': 0,
                'active_job_id': None,
                'active_inbound_event_id': None,
                'pending_callback_count': 0,
            },
            'old_runtime': {'state': 'idle', 'health': 'healthy', 'pane_id': '%1', 'active_pane_id': '%1'},
            'new_runtime': {'state': 'idle', 'health': 'healthy', 'pane_id': '%2', 'active_pane_id': '%2'},
            'result': {'agent': command.agent_name, 'status': 'restarted', 'pane_id': '%2'},
        }

    monkeypatch.setattr(phase2_module, 'restart_agent', _restart_agent)

    stdout = StringIO()
    stderr = StringIO()
    code = maybe_handle_phase2(['restart', 'agent1'], cwd=tmp_path, stdout=stdout, stderr=stderr)

    assert code == 0
    assert calls == [('proj-restart', 'agent1')]
    assert 'restart_status: ok\n' in stdout.getvalue()
    assert 'agent_name: agent1\n' in stdout.getvalue()
    assert 'restart_busy_gate: passed=true' in stdout.getvalue()
    assert 'old_runtime: state=idle health=healthy pane_id=%1 active_pane_id=%1' in stdout.getvalue()
    assert 'new_runtime: state=idle health=healthy pane_id=%2 active_pane_id=%2' in stdout.getvalue()
    assert stderr.getvalue() == ''


def test_restart_service_uses_current_mounted_daemon(monkeypatch) -> None:
    import cli.services.restart as restart_module

    calls: list[str] = []

    class _Client:
        def project_restart_agent(self, agent_name: str) -> dict:
            calls.append(agent_name)
            return {'restart_status': 'ok', 'agent_name': agent_name}

    monkeypatch.setattr(
        restart_module,
        'connect_current_mounted_daemon',
        lambda context: SimpleNamespace(client=_Client()),
    )

    payload = restart_module.restart_agent(
        SimpleNamespace(),
        ParsedRestartCommand(project=None, agent_name='agent1'),
    )

    assert payload == {'restart_status': 'ok', 'agent_name': 'agent1'}
    assert calls == ['agent1']


def test_project_restart_agent_handler_rejects_unknown_with_current_graph_list() -> None:
    handler = build_project_restart_agent_handler(_app(runtimes={}))

    payload = handler({'agent_name': 'missing'})

    assert payload['restart_status'] == 'failed'
    assert payload['reason'] == 'unknown_agent'
    assert payload['restartable_agents'] == ['agent1', 'agent2']


def test_project_restart_agent_handler_blocks_busy_runtime(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        project_restart,
        'restart_project_agent_panes_in_place',
        lambda app, *, agent_names: calls.append(agent_names),
    )
    handler = build_project_restart_agent_handler(
        _app(runtimes={'agent1': _runtime(state=AgentState.BUSY)})
    )

    payload = handler({'agent_name': 'agent1'})

    assert payload['restart_status'] == 'blocked'
    assert payload['busy_gate']['passed'] is False
    assert {'reason': 'runtime_active', 'detail': 'state=busy'} in payload['blockers']
    assert calls == []


def test_project_restart_agent_handler_blocks_pending_reply_and_callback(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        project_restart,
        'restart_project_agent_panes_in_place',
        lambda app, *, agent_names: calls.append(agent_names),
    )
    edge = SimpleNamespace(
        edge_id='cb_1',
        parent_agent='agent1',
        callback_target_agent='agent1',
        child_job_id='job_child',
        state=SimpleNamespace(value='child_completed'),
    )
    dispatcher = _Dispatcher(
        queue_agent={
            'queue_depth': 1,
            'pending_reply_count': 1,
            'active_inbound_event_id': 'iev_reply',
        },
        callback_edges=(edge,),
    )
    handler = build_project_restart_agent_handler(
        _app(runtimes={'agent1': _runtime()}, dispatcher=dispatcher)
    )

    payload = handler({'agent_name': 'agent1'})

    assert payload['restart_status'] == 'blocked'
    reasons = [item['reason'] for item in payload['blockers']]
    assert 'queue_depth' in reasons
    assert 'pending_reply_delivery' in reasons
    assert 'active_inbound_delivery' in reasons
    assert 'pending_chain_continuation' in reasons
    assert calls == []


def test_project_restart_agent_handler_blocks_on_stale_role_digest(monkeypatch, tmp_path: Path) -> None:
    session = SimpleNamespace(
        data={
            'ccb_role_id': 'test.locked',
            'ccb_role_version': '1.0.0',
            'ccb_role_digest': 'sha256:olddigest',
        },
        start_cmd='reuse-session',
    )
    monkeypatch.setattr(
        project_restart,
        '_load_agent_provider_session',
        lambda app, agent_name, runtime: session,
    )
    monkeypatch.setattr(
        project_restart,
        'load_installed_role',
        lambda role_id: SimpleNamespace(id='test.locked', version='2.0.0', root=tmp_path / 'roles' / 'test.locked'),
    )
    monkeypatch.setattr(project_restart, 'installed_role_metadata', lambda role_id: {'digest': 'sha256:newdigest'})

    app = _app(runtimes={'agent1': _runtime(pane_id='%1')})
    app.project_namespace = SimpleNamespace(
        load=lambda: SimpleNamespace(tmux_socket_path=str(tmp_path / '.tmux' / 'tmux.sock'))
    )
    handler = build_project_restart_agent_handler(app)

    payload = handler({'agent_name': 'agent1'})

    assert payload['status'] == 'failed'
    assert payload['restart_status'] == 'failed'
    assert payload['reason'] == 'role_digest_changed_fresh_restart_unsupported'
    assert payload['result']['status'] == 'failed'
    assert payload['result']['reason'] == 'role_digest_changed_fresh_restart_unsupported'
    assert payload['result']['detail'].startswith('role_id=test.locked launch_version=1.0.0')


def test_project_restart_agent_handler_restarts_one_agent(monkeypatch) -> None:
    calls: list[tuple[str, ...]] = []

    def _restart(app_arg, *, agent_names):
        calls.append(agent_names)
        return ({'agent': agent_names[0], 'status': 'restarted', 'pane_id': '%9'},)

    monkeypatch.setattr(project_restart, 'restart_project_agent_panes_in_place', _restart)
    handler = build_project_restart_agent_handler(
        _app(runtimes={'agent1': _runtime(pane_id='%1'), 'agent2': _runtime(pane_id='%2')})
    )

    payload = handler({'agent_name': 'agent1'})

    assert payload['restart_status'] == 'ok'
    assert payload['agent_name'] == 'agent1'
    assert payload['old_runtime']['pane_id'] == '%1'
    assert payload['result'] == {'agent': 'agent1', 'status': 'restarted', 'pane_id': '%9'}
    assert calls == [('agent1',)]


def test_project_restart_agent_handler_defers_herdr_namespace_without_tmux_backend(monkeypatch) -> None:
    app = _app(runtimes={'agent1': _runtime(pane_id='herdr-pane-1')})
    app.project_namespace = SimpleNamespace(
        load=lambda: SimpleNamespace(
            namespace_backend_family='herdr-native',
            backend_impl='herdr',
            tmux_socket_path='',
        )
    )
    handler = build_project_restart_agent_handler(app)

    payload = handler({'agent_name': 'agent1'})

    assert payload['status'] == 'unsupported'
    assert payload['restart_status'] == 'deferred'
    assert payload['reason'] == 'deferred_to_provider_runtime_on_herdr'
    assert payload['result']['status'] == 'deferred'
    assert payload['result']['backend_impl'] == 'herdr'
    assert payload['result']['restart_evidence'] == {
        'backend_impl': 'herdr',
        'namespace_backend_family': 'herdr-native',
        'restart_surface': 'provider_runtime_required',
        'restart_status': 'deferred',
        'reason': 'deferred_to_provider_runtime_on_herdr',
        'respawn_evidence': 'not_attempted',
        'session_binding_evidence': 'not_attempted',
        'agent': 'agent1',
    }
    assert payload['old_runtime']['pane_id'] == 'herdr-pane-1'
    assert payload['new_runtime']['pane_id'] == 'herdr-pane-1'


def test_project_restart_agent_socket_targets_one_agent(tmp_path: Path, monkeypatch) -> None:
    project_root = tmp_path / 'repo-restart-socket'
    _write(project_root / '.ccb' / 'ccb.config', 'agent1:codex,agent2:codex\n')
    app = CcbdApp(project_root)
    monkeypatch.setattr(
        app,
        'execute_project_stop',
        lambda **kwargs: SimpleNamespace(to_record=lambda: {'status': 'ok'}, unsettled_workers=()),
    )
    calls: list[tuple[str, ...]] = []

    def _restart(app_arg, *, agent_names):
        calls.append(agent_names)
        return ({'agent': agent_names[0], 'status': 'restarted', 'pane_id': '%7'},)

    monkeypatch.setattr(project_restart, 'restart_project_agent_panes_in_place', _restart)

    thread = threading.Thread(target=app.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
    thread.start()
    _wait_for_socket(app.paths.ccbd_socket_path)
    client = CcbdClient(app.paths.ccbd_socket_path)

    payload = client.project_restart_agent('agent1')
    client.shutdown()
    thread.join(timeout=2)

    assert payload['restart_status'] == 'ok'
    assert payload['agent_name'] == 'agent1'
    assert calls == [('agent1',)]
    assert not thread.is_alive()


class _Wake:
    """A named restart meeting a sealed sleeping native pane: every proof and admission call is recorded."""

    def __init__(self) -> None:
        self.saved = {'phase': 'hibernated', 'binding': {'pane': '%7', 'socket': '/run/tmux.sock', 'launch': 'launch-1'},
                      'checkpoint': {'session_id': 'session-7', 'leaf_id': 'leaf-7'}}
        self.proof_error = None       # what the proof before the locks raises instead of the record
        self.on_proof = None          # runs between the proof and the locks: what may move meanwhile
        self.locked_record = self.saved
        self.locked_identity = self.saved['binding']
        self.guard_error = None       # what the slot's own gates raise under the locks
        self.refusal = None           # what the coordinator's admission answers
        self.row = None               # the coordinator's cached presentation of a wake under way
        self.calls: list[tuple] = []
        self.held: list[tuple[bool, bool]] = []
        self.worker = SimpleNamespace(_guard=self._guard)
        self.maintenance, self.chain = threading.Lock(), threading.RLock()

    def _guard(self) -> None:
        self.calls.append(('guard',))
        if self.guard_error is not None:
            raise self.guard_error

    def interactive_worker(self, name):
        self.calls.append(('capture', name))
        return self.worker

    def queue_retained_wake(self, name, worker):
        self.calls.append(('queue', name, worker))
        self.held.append((self.maintenance.locked(), self.chain._is_owned()))
        return self.refusal

    def panel(self, action):
        self.calls.append(('panel', action))
        return {'status': 'ok', 'agents': [dict(self.row, name='agent1')] if self.row else []}

    def inspect_hibernated(self, dispatcher, name):
        self.calls.append(('prove', name))
        if self.proof_error is not None:
            raise self.proof_error
        if self.on_proof is not None:
            self.on_proof()
        return self.saved

    def mounted_binding(self, dispatcher, name):
        self.calls.append(('bind', name))
        return object()

    def identity(self, binding, spec):
        return self.locked_identity

    def read_record(self, path):
        self.calls.append(('record', path))
        if isinstance(self.locked_record, Exception):
            raise self.locked_record
        return self.locked_record

    def ops(self) -> list[str]:
        return [call[0] for call in self.calls]


def _wake_app(monkeypatch, tmp_path: Path, *, queue_agent: dict | None = None):
    """The handler's view of a project whose one agent is a sealed sleeping native pane."""
    wake = _Wake()
    dispatcher = _Dispatcher(queue_agent=queue_agent)
    dispatcher._layout = tmp_path
    dispatcher._chain_transition_lock = wake.chain
    dispatcher._residency = wake
    dispatcher._registry = SimpleNamespace(spec_for=lambda name: object())
    monkeypatch.setattr(project_restart.interactive_hibernation, 'retained', lambda layout, name: True)
    monkeypatch.setattr(project_restart.interactive_hibernation, 'record_path',
                        lambda layout, name: tmp_path / 'agent1' / 'interactive-hibernation.json')
    for name in ('inspect_hibernated', 'mounted_binding', 'identity'):
        monkeypatch.setattr(project_restart.interactive_hibernation_restart, name, getattr(wake, name))
    monkeypatch.setattr(project_restart, 'read_record', wake.read_record)
    app = _app(runtimes={'agent1': _runtime(pane_id='%7')}, dispatcher=dispatcher)
    app.start_maintenance_lock = wake.maintenance
    return app, wake


def _ordinary_restart(monkeypatch) -> list[tuple[str, ...]]:
    """Record every ordinary in-place restart; a wake must never become one."""
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        project_restart,
        'restart_project_agent_panes_in_place',
        lambda app, *, agent_names: calls.append(agent_names) or ({'agent': agent_names[0], 'status': 'restarted', 'pane_id': '%9'},),
    )
    return calls


def test_named_restart_of_a_sealed_sleeping_pane_queues_one_wake_and_restarts_nothing(monkeypatch, tmp_path: Path) -> None:
    app, wake = _wake_app(monkeypatch, tmp_path)
    restarted = _ordinary_restart(monkeypatch)

    payload = build_project_restart_agent_handler(app)({'agent_name': 'agent1'})

    assert payload['status'] == 'accepted' and payload['restart_status'] == 'wake_queued'
    assert payload['reason'] == 'interactive_hibernated'
    assert payload['result'] == {'agent': 'agent1', 'status': 'wake_queued', 'action': 'wake', 'pane_id': '%7'}
    assert payload['old_runtime'] == payload['new_runtime']  # same pane: nothing was replaced
    assert 'recreate_reason' not in payload
    assert wake.ops() == ['capture', 'prove', 'guard', 'bind', 'record', 'queue']
    assert wake.held == [(True, True)]  # maintenance, then chain, then the coordinator's own lock
    assert wake.calls[-1][2] is wake.worker  # the captured slot itself, never a fresh lookup
    assert not wake.maintenance.locked()  # released before the executor's wake may take it
    assert restarted == []


def test_named_restart_of_an_unproven_sleep_is_blocked_with_a_safe_code_and_queues_nothing(monkeypatch, tmp_path: Path) -> None:
    app, wake = _wake_app(monkeypatch, tmp_path)
    wake.proof_error = OSError('/secret/path/to/pane')
    restarted = _ordinary_restart(monkeypatch)

    payload = build_project_restart_agent_handler(app)({'agent_name': 'agent1'})

    assert payload['restart_status'] == 'blocked' and payload['reason'] == 'worker_not_settled'
    assert payload['blockers'] == [{'reason': 'worker_not_settled', 'detail': 'oserror'}]
    assert '/secret' not in str(payload)
    assert wake.ops() == ['capture', 'prove', 'panel']  # refused before any lock, nothing held
    assert restarted == []


def test_named_restart_of_a_waking_pane_answers_the_cached_wake_and_queues_no_second(monkeypatch, tmp_path: Path) -> None:
    app, wake = _wake_app(monkeypatch, tmp_path)
    wake.proof_error = Blocked('wake_in_progress')
    wake.row = {'name': 'agent1', 'state': 'awaiting_user', 'reason': 'awaiting_user', 'pending': 'wake'}
    restarted = _ordinary_restart(monkeypatch)

    payload = build_project_restart_agent_handler(app)({'agent_name': 'agent1'})

    assert payload['restart_status'] == 'blocked'
    assert payload['blockers'] == [{'reason': 'worker_not_settled', 'detail': 'wake_in_progress'}]
    assert payload['result'] == {'agent': 'agent1', 'status': 'blocked', 'reason': 'worker_not_settled', 'detail': 'wake_in_progress',
                                 'wake': {'name': 'agent1', 'state': 'awaiting_user', 'reason': 'awaiting_user', 'pending': 'wake'}}
    assert 'queue' not in wake.ops() and restarted == []


def test_named_restart_behind_a_pending_manual_wake_is_busy(monkeypatch, tmp_path: Path) -> None:
    app, wake = _wake_app(monkeypatch, tmp_path)
    wake.refusal = 'busy'
    restarted = _ordinary_restart(monkeypatch)

    payload = build_project_restart_agent_handler(app)({'agent_name': 'agent1'})

    assert payload['restart_status'] == 'blocked'
    assert payload['blockers'] == [{'reason': 'worker_not_settled', 'detail': 'busy'}]
    assert wake.ops() == ['capture', 'prove', 'guard', 'bind', 'record', 'queue', 'panel']
    assert restarted == []


@pytest.mark.parametrize('moved,detail', [
    (lambda wake: setattr(wake, 'locked_record', {**wake.saved, 'phase': 'waking'}), 'generation_changed'),
    (lambda wake: setattr(wake, 'locked_record', FileNotFoundError()), 'generation_changed'),
    (lambda wake: setattr(wake, 'locked_identity', {**wake.saved['binding'], 'launch': 'launch-2'}), 'checkpoint_owner_changed'),
    (lambda wake: setattr(wake, 'guard_error', Blocked('dispatch_blocked')), 'dispatch_blocked'),
], ids=['record-moved', 'record-vanished', 'binding-moved', 'slot-gate'])
def test_named_restart_rechecks_the_proof_under_the_locks_and_queues_nothing_once_it_moved(
    monkeypatch, tmp_path: Path, moved, detail: str,
) -> None:
    app, wake = _wake_app(monkeypatch, tmp_path)
    moved(wake)
    restarted = _ordinary_restart(monkeypatch)

    payload = build_project_restart_agent_handler(app)({'agent_name': 'agent1'})

    assert payload['restart_status'] == 'blocked'
    assert payload['blockers'] == [{'reason': 'worker_not_settled', 'detail': detail}]
    assert 'queue' not in wake.ops() and restarted == []
    assert not wake.maintenance.locked() and not wake.chain._is_owned()


def test_named_restart_rechecks_the_busy_gate_under_the_locks(monkeypatch, tmp_path: Path) -> None:
    queue_agent = {'queue_depth': 0, 'pending_reply_count': 0, 'active_inbound_event_id': None}
    app, wake = _wake_app(monkeypatch, tmp_path, queue_agent=queue_agent)
    wake.on_proof = lambda: queue_agent.update(queue_depth=1)  # a job arrived while the proof ran
    restarted = _ordinary_restart(monkeypatch)

    payload = build_project_restart_agent_handler(app)({'agent_name': 'agent1'})

    assert payload['restart_status'] == 'blocked'
    assert payload['busy_gate']['passed'] is False
    assert {'reason': 'queue_depth', 'detail': '1'} in payload['blockers']
    assert wake.ops() == ['capture', 'prove', 'guard'] and restarted == []


def test_named_restart_of_a_resident_pane_keeps_the_ordinary_restart(monkeypatch, tmp_path: Path) -> None:
    app, wake = _wake_app(monkeypatch, tmp_path)
    monkeypatch.setattr(project_restart.interactive_hibernation, 'retained', lambda layout, name: False)
    restarted = _ordinary_restart(monkeypatch)

    payload = build_project_restart_agent_handler(app)({'agent_name': 'agent1'})

    assert payload['restart_status'] == 'ok' and restarted == [('agent1',)]
    assert wake.calls == []


def test_bulk_restart_never_queues_a_wake_even_for_a_one_agent_project(monkeypatch, tmp_path: Path) -> None:
    app, wake = _wake_app(monkeypatch, tmp_path)
    app.config = SimpleNamespace(agents={'agent1': object()})
    app.project_namespace = SimpleNamespace(load=lambda: SimpleNamespace())
    bulk: list[tuple[str, ...]] = []
    monkeypatch.setattr(project_restart, 'restart_project_agent_panes_in_place',
                        lambda app, *, agent_names: bulk.append(agent_names) or ())

    payload, after_response = project_restart.build_project_restart_panes_handler(app)({})
    after_response()

    assert payload['status'] == 'scheduled' and payload['agent_names'] == ['agent1']
    assert bulk == [('agent1',)] and wake.calls == []


def test_phase2_restart_prints_wake_queued_as_queued_never_as_restarted(monkeypatch, tmp_path: Path) -> None:
    import cli.phase2 as phase2_module

    monkeypatch.setattr(phase2_module, '_build_context',
                        lambda command, cwd, out: SimpleNamespace(project=SimpleNamespace(project_root=tmp_path, project_id='proj-restart')))
    monkeypatch.setattr(phase2_module, 'ensure_bootstrap_project_config', lambda project_root: None)
    monkeypatch.setattr(phase2_module, 'restart_agent', lambda context, command: {
        'status': 'accepted',
        'restart_status': 'wake_queued',
        'agent_name': command.agent_name,
        'reason': 'interactive_hibernated',
        'result': {'agent': command.agent_name, 'status': 'wake_queued', 'action': 'wake', 'pane_id': '%7'},
    })
    stdout, stderr = StringIO(), StringIO()

    code = maybe_handle_phase2(['restart', 'agent1'], cwd=tmp_path, stdout=stdout, stderr=stderr)

    out = stdout.getvalue()
    assert code == 0 and stderr.getvalue() == ''
    assert 'restart_status: wake_queued\n' in out
    assert 'Wake queued for the original session; readiness not yet confirmed.\n' in out
    assert 'restart_result: agent=agent1 status=wake_queued action=wake pane_id=%7\n' in out
    assert 'restarted' not in out


def test_phase2_restart_blocked_behind_a_wake_shows_the_cached_wake(monkeypatch, tmp_path: Path) -> None:
    import cli.phase2 as phase2_module

    monkeypatch.setattr(phase2_module, '_build_context',
                        lambda command, cwd, out: SimpleNamespace(project=SimpleNamespace(project_root=tmp_path, project_id='proj-restart')))
    monkeypatch.setattr(phase2_module, 'ensure_bootstrap_project_config', lambda project_root: None)
    monkeypatch.setattr(phase2_module, 'restart_agent', lambda context, command: {
        'status': 'blocked',
        'restart_status': 'blocked',
        'agent_name': command.agent_name,
        'reason': 'worker_not_settled',
        'blockers': [{'reason': 'worker_not_settled', 'detail': 'wake_in_progress'}],
        'result': {'agent': command.agent_name, 'status': 'blocked', 'reason': 'worker_not_settled', 'detail': 'wake_in_progress',
                   'wake': {'name': command.agent_name, 'state': 'awaiting_user', 'pending': 'wake'}},
    })
    stdout, stderr = StringIO(), StringIO()

    code = maybe_handle_phase2(['restart', 'agent1'], cwd=tmp_path, stdout=stdout, stderr=stderr)

    out = stdout.getvalue()
    assert code == 1
    assert 'blocker: reason=worker_not_settled detail=wake_in_progress\n' in out
    assert 'wake: name=agent1 state=awaiting_user pending=wake\n' in out
    assert 'restart_result: agent=agent1 status=blocked reason=worker_not_settled detail=wake_in_progress\n' in out
    assert 'Wake queued' not in out
