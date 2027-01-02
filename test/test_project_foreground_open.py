"""``project_foreground_open``: the wake a foreground open of the project asks for, for every eligible Agent at once.

``ccb`` sends it once tmux lists its own client. On the daemon it is a strict shape that names
nothing, served through the service graph and refused while the daemon stops. The residency
coordinator turns it into the panel's own manual wake for each Agent an ``auto`` policy keeps
asleep, on that Agent's own key and under its budgets, so nothing is opened twice. What no wake
may touch is skipped without a word, a busy budget is waited for instead of refusing the batch,
and an instance that never held a session is left cold for its first task or a person.
"""
from __future__ import annotations

from dataclasses import replace
import os
from types import SimpleNamespace as NS

import pytest

from ccbd.handlers import build_project_foreground_open_handler
from ccbd.handlers.project_residency import MAX_PANEL_AGENTS
from ccbd.services.dispatcher import JobDispatcher
from ccbd.services.dispatcher_runtime.residency_runtime import managed as m
from ccbd.services.dispatcher_runtime.residency_runtime import workers as w
from ccbd.services.lifecycle import CcbdLifecycleStore, build_lifecycle
from ccbd.services.registry import AgentRegistry
from ccbd.socket_client import CcbdClientError
from provider_backends.residency import policy, transport
from storage.paths import PathLayout
from test_ccbd_residency import StubBudget, _attach, _bootstrap, _config, _runtime, _NOW
from test_residency_managed import CP, _process, _status
from test_residency_panel import Pane, Supervisor, _project, _row
from test_residency_rpc import NOW, REFUSED, _app, _serving

ROW = {'name': 'coder', 'provider': 'pi', 'mode': 'auto', 'state': 'hibernated', 'pending': 'wake'}
# Nothing but ``{}``: an action, an Agent, a subset, a project, a path, an id, a start or a client.
MALFORMED = [
    None, [], 'open', {'action': 'open'}, {'action': 'status'}, {'agent': 'coder'}, {'agents': ['coder']},
    {'project_id': 'p'}, {'project_root': '/elsewhere'}, {'path': '/elsewhere'}, {'id': 'x'},
    {'force': True}, {'startup_run_id': 'run-1'}, {'client_pid': 4242},
]


# --- the handler and the registered op --------------------------------------------------------


class Open:
    """A scripted residency coordinator: the one call the op makes is recorded and answered per the contract."""

    def __init__(self, answer: dict | None = None) -> None:
        self.answer = answer if answer is not None else {'status': 'accepted', 'agents': [ROW]}
        self.calls = 0

    def queue_foreground_open(self) -> dict:
        self.calls += 1
        return self.answer


def test_the_empty_request_reaches_the_coordinator_and_its_answer_is_the_payload() -> None:
    coordinator = Open()
    handle = build_project_foreground_open_handler(NS(_residency=coordinator))

    assert handle({}) == {'status': 'accepted', 'agents': [ROW]}
    assert coordinator.calls == 1


@pytest.mark.parametrize('payload', MALFORMED)
def test_anything_else_is_refused_before_the_coordinator(payload) -> None:
    coordinator = Open()
    handle = build_project_foreground_open_handler(NS(_residency=coordinator))

    assert handle(payload) == REFUSED
    assert coordinator.calls == 0


def test_an_answer_never_carries_more_rows_than_the_config_control_reads() -> None:
    rows = [dict(ROW, name=f'agent{i}') for i in range(MAX_PANEL_AGENTS + 1)]
    coordinator = Open({'status': 'accepted', 'agents': rows})
    handle = build_project_foreground_open_handler(NS(_residency=coordinator))

    assert handle({}) == {'status': 'accepted', 'agents': rows[:MAX_PANEL_AGENTS]}
    assert len(coordinator.answer['agents']) == MAX_PANEL_AGENTS + 1  # the coordinator's own answer is left alone


def test_the_op_is_served_through_the_daemons_socket_and_queues_on_the_coordinator_alone(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    consulted: list[bool] = []
    # An accepted wake on the worker-backed Agent would run against a real pane: only the wiring is under test.
    monkeypatch.setattr(app.dispatcher._residency, 'queue_foreground_open',
                        lambda: consulted.append(True) or {'status': 'accepted', 'agents': []})

    with _serving(app) as client:
        call = client.with_timeout(10).request
        assert call('project_foreground_open', {}) == {'status': 'accepted', 'agents': []}
        assert call('project_foreground_open', {'agent': 'coder'}) == REFUSED

    assert consulted == [True]


def test_no_foreground_open_is_served_while_the_daemon_is_stopping(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    consulted: list[bool] = []
    monkeypatch.setattr(app.dispatcher._residency, 'queue_foreground_open',
                        lambda: consulted.append(True) or {'status': 'accepted', 'agents': []})
    app.lifecycle_store.save(build_lifecycle(
        project_id=app.project_id,
        occurred_at=NOW,
        desired_state='stopped',
        phase='stopping',
        generation=1,
        keeper_pid=app.keeper_pid,
        owner_pid=app.pid,
        owner_daemon_instance_id=app.daemon_instance_id,
        config_signature=str(app.config_identity.get('config_signature') or '') or None,
        socket_path=app.paths.ccbd_socket_path,
        shutdown_intent='kill',
    ))

    with _serving(app) as client:
        with pytest.raises(CcbdClientError, match='lifecycle_stopping'):
            client.with_timeout(10).request('project_foreground_open', {})

    assert consulted == []


# --- the coordinator: who is woken --------------------------------------------------------------


class Worker:
    """A worker the coordinator may ask to wake: it records what it was asked and answers nothing else."""

    def __init__(self, state: str, *, native: bool = False) -> None:
        self.summary = {'residency_state': state}
        # A native pane's effective policy is its own: its spec's reads ``always`` for every retained pane.
        self.panel_mode = 'auto' if native else None
        self.activations: list[bool] = []

    def activate(self, _observation, *, restore_only: bool = False) -> None:
        self.activations.append(restore_only)

    def observe(self, _observation) -> None:
        pass

    def can_claim(self, _candidate=None) -> bool:
        return False


def _coordinator(tmp_path, agents: dict[str, tuple[str, str | None, str]], **kwargs) -> NS:
    """A dispatcher whose configured Agents each have a scripted worker.

    ``agents`` maps a name to ``(provider, residency, state)``: the policy its spec asks for and
    the state its worker last published. ``residency`` is the ``CCB_RESIDENCY`` the spec carries;
    ``None`` is a native pane, whose effective policy is its own ``auto`` while its spec's reads
    ``always``. The budgets are stubs: nothing of the host's is touched.
    """
    root = tmp_path / 'repo'
    ctx = _bootstrap(root)
    layout = PathLayout(root)
    config = _config(*agents)
    for name, (provider, residency, _state) in agents.items():
        config.agents[name] = replace(config.agents[name], provider=provider,
                                      env={'CCB_RESIDENCY': residency} if residency else {})
    registry = AgentRegistry(layout, config)
    for name in agents:
        registry.upsert(_runtime(name, ctx, layout))
    d = JobDispatcher(layout, config, registry, clock=lambda: _NOW)
    kwargs.setdefault('host_budget', StubBudget())
    kwargs.setdefault('project_budget', StubBudget())
    coordinator, executor = _attach(d, **kwargs)
    workers = {}
    for name, (_provider, residency, state) in agents.items():
        workers[name] = Worker(state, native=residency is None)
        coordinator._workers[name] = workers[name]
    return NS(d=d, ctx=ctx, coordinator=coordinator, executor=executor, workers=workers,
              host=coordinator._host_budget, project=coordinator._project_budget)


def _pending(answer: dict) -> list[str]:
    return [row['name'] for row in answer['agents'] if row.get('pending') == 'wake']


def _row_of(f, name: str) -> dict:
    return next(row for row in f.coordinator.panel('status')['agents'] if row['name'] == name)


def test_the_open_queues_the_panels_own_wake_for_every_auto_agent_asleep_project_wide(tmp_path) -> None:
    f = _coordinator(tmp_path, {
        'omp': ('omp', 'auto', 'hibernated'),
        'demo': ('codex', 'auto', 'unknown'),      # mounted a moment ago, in a window nobody focused
        'native': ('pi', None, 'hibernated'),      # a retained pane whose spec's policy reads always
        'ondemand': ('claude', 'ondemand', 'cold'),
        'ordinary': ('claude', 'always', 'always'),
        'awake': ('omp', 'auto', 'resident'),
    })

    answer = f.coordinator.queue_foreground_open()

    assert answer['status'] == 'accepted'
    assert _pending(answer) == ['omp', 'demo', 'native']
    assert f.executor.submissions == [('omp', 0.0), ('demo', 0.0), ('native', 0.0)]  # each on its own key, none run here
    f.executor.run_all()
    assert {name: worker.activations for name, worker in f.workers.items()} == {
        'omp': [True], 'demo': [True], 'native': [True],
        'ondemand': [], 'ordinary': [], 'awake': []}
    assert {name: _row_of(f, name).get('last_result') for name in ('omp', 'demo', 'native')} == {
        'omp': 'ok', 'demo': 'ok', 'native': 'ok'}
    assert all('last_action' not in _row_of(f, name) for name in ('ondemand', 'ordinary', 'awake'))


@pytest.mark.parametrize('held', [
    'pending', 'waking', 'awaiting_user', 'wake_timeout', 'wake_blocked', 'stopped', 'disabled',
])
def test_the_open_skips_what_no_wake_may_touch(tmp_path, held) -> None:
    f = _coordinator(tmp_path, {'omp': ('omp', 'auto', 'hibernated'), 'demo': ('codex', 'auto', 'hibernated')})
    if held == 'pending':
        f.coordinator._slots['demo'].manual = 'wake'  # a hotkey wake or a restart already owes it
    elif held in {'waking', 'awaiting_user', 'wake_timeout', 'wake_blocked'}:
        f.workers['demo'].summary['residency_state'] = held  # an opening its own wake still owns
    elif held == 'stopped':
        f.d._registry.upsert(replace(f.d._registry.get('demo'), desired_state='stopped'))
    elif held == 'disabled':
        f.d._config.agents['demo'] = replace(f.d._config.agents['demo'], dispatch_disabled=True)

    answer = f.coordinator.queue_foreground_open()

    assert answer['status'] == 'accepted'
    # One submit, omp's own key alone: a pending wake already owed by demo is never queued a second time.
    assert f.executor.submissions == [('omp', 0.0)]
    f.executor.run_all()
    assert f.workers['demo'].activations == [] and f.workers['omp'].activations == [True]


def test_the_open_is_refused_while_the_daemon_stops_or_the_coordinator_is_closed(tmp_path) -> None:
    f = _coordinator(tmp_path, {'omp': ('omp', 'auto', 'hibernated')})
    f.d._layout.ccbd_dir.mkdir(parents=True, exist_ok=True)
    CcbdLifecycleStore(f.d._layout).save(build_lifecycle(
        project_id=f.d._layout.project_id, occurred_at=NOW, desired_state='stopped', phase='stopping', generation=1,
        keeper_pid=4242, owner_pid=os.getpid(), owner_daemon_instance_id='daemon', config_signature=None,
        socket_path=str(f.d._layout.ccbd_socket_path), shutdown_intent='kill',
    ))

    assert f.coordinator.queue_foreground_open() == {'status': 'blocked', 'reason': 'lifecycle_stopping', 'agents': []}
    assert f.executor.submissions == []
    f.coordinator.close()
    assert f.coordinator.queue_foreground_open() == {'status': 'blocked', 'reason': 'closed', 'agents': []}
    assert f.executor.submissions == []


def test_an_open_while_its_wakes_are_still_pending_queues_nothing_twice(tmp_path) -> None:
    f = _coordinator(tmp_path, {'omp': ('omp', 'auto', 'hibernated')})

    assert f.coordinator.queue_foreground_open()['status'] == 'accepted'
    assert f.coordinator.queue_foreground_open()['status'] == 'accepted'

    assert f.executor.submissions == [('omp', 0.0)]
    f.executor.run_all()
    assert f.workers['omp'].activations == [True]
    assert f.coordinator.queue_foreground_open()['status'] == 'accepted'  # a later open is a new event
    f.executor.run_all()
    assert f.workers['omp'].activations == [True, True]


# --- the coordinator: the budgets --------------------------------------------------------------


def test_a_busy_budget_is_waited_for_without_repeating_the_wake(tmp_path) -> None:
    f = _coordinator(tmp_path, {'omp': ('omp', 'auto', 'hibernated')})
    f.host.available = False

    assert f.coordinator.queue_foreground_open()['status'] == 'accepted'
    f.executor.run_all()
    # Nothing is recorded: the wake stays pending on its own key and is asked again after the backoff.
    assert f.workers['omp'].activations == [] and f.executor.delayed == {'omp': 1.0}
    for delay in (2.0, 4.0, 8.0, 16.0):
        f.executor.release_backoff()
        f.executor.run_all()
        assert f.executor.delayed == {'omp': delay} and f.workers['omp'].activations == []
        assert _row_of(f, 'omp')['pending'] == 'wake'
    f.executor.release_backoff()
    f.executor.run_all()  # the sixth refusal is the last: the wake is over, and the panel says why
    assert f.executor.delayed == {} and f.workers['omp'].activations == []
    assert _row_of(f, 'omp') == dict(name='omp', provider='omp', mode='auto', state='hibernated',
                                     reason='budget_busy', last_action='wake', last_result='blocked')
    assert f.host.held == [] and f.project.held == []
    assert [delay for _key, delay in f.executor.submissions] == [0.0, 1.0, 2.0, 4.0, 8.0, 16.0]

    f.host.available = True
    assert f.coordinator.queue_foreground_open()['status'] == 'accepted'
    f.executor.run_all()
    assert f.workers['omp'].activations == [True]
    assert _row_of(f, 'omp') == dict(name='omp', provider='omp', mode='auto', state='hibernated',
                                     last_action='wake', last_result='ok')


def test_a_manual_wake_refused_by_a_busy_budget_is_still_over(tmp_path) -> None:
    f = _coordinator(tmp_path, {'omp': ('omp', 'auto', 'hibernated')})
    f.host.available = False

    assert f.coordinator.panel('wake', 'omp')['status'] == 'accepted'
    f.executor.run_all()

    assert f.executor.delayed == {} and f.workers['omp'].activations == []
    assert _row_of(f, 'omp')['reason'] == 'budget_busy'


# --- the coordinator: an instance that never held a session ------------------------------------


def _auto_omp(tmp_path, monkeypatch) -> NS:
    """The project's one Agent on an ``auto`` OMP pane; only the pane's worker is scripted, as the panel's own fixture."""
    f = _project(tmp_path, monkeypatch, 'omp', 'auto')
    control = Pane()
    binding = NS(pid=777, born=444, identity={'launch': 'launch'}, call=control.call, rt=f.rt, lease=f.lease,
                 digest=policy.signature(f.d._config.agents['omp']), checkpoint=control.checkpoint,
                 first_launch=lambda: control.target, cold_launch=lambda: control.target, ondemand=True)

    def bind(dispatcher, name):
        binding.rt = dispatcher._registry.get(name)
        return binding

    monkeypatch.setattr(w, 'Binding', bind)
    f.control, f.binding, f.slot = control, binding, f.coordinator._workers['omp']
    return f


def test_the_open_never_opens_a_fresh_session_for_a_pane_that_never_had_one(tmp_path, monkeypatch) -> None:
    f = _auto_omp(tmp_path, monkeypatch)
    f.control.phase, f.control.target = 'cold', {}  # a launch that bound no history: the first task may open fresh

    assert f.coordinator.queue_foreground_open()['status'] == 'accepted'
    f.executor.run_all()

    assert 'wake' not in f.control.ops()
    assert _row(f) == dict(name='omp', provider='omp', mode='auto', state='cold',
                           reason='never_opened', last_action='wake', last_result='blocked')

    f.control.phase, f.control.calls, f.control.target = 'cold', [], dict(  # the prior session its launch bound
        session_id='native', session_path='/example')
    assert f.coordinator.queue_foreground_open()['status'] == 'accepted'
    f.executor.run_all()
    assert f.control.ops() == ['status', 'wake', 'status', 'publish', 'status', 'status']
    assert _row(f) == dict(name='omp', provider='omp', mode='auto', state='resident',
                           last_action='wake', last_result='ok')
    assert f.slot.ready is None  # woken for the terminal alone: the next real head claims it


def test_a_person_may_still_open_that_pane_from_the_panel(tmp_path, monkeypatch) -> None:
    f = _auto_omp(tmp_path, monkeypatch)
    f.control.phase, f.control.target = 'cold', {}

    assert f.coordinator.panel('wake', 'omp')['status'] == 'accepted'
    f.executor.run_all()

    assert 'wake' in f.control.ops()
    assert _row(f) == dict(name='omp', provider='omp', mode='auto', state='resident',
                           last_action='wake', last_result='ok')


def _supervised(tmp_path, monkeypatch) -> NS:
    """The project's one Agent on an ``auto`` supervisor; only the supervisor is scripted, as the panel's own fixture."""
    f = _project(tmp_path, monkeypatch, 'claude', 'auto')
    monkeypatch.setattr(transport, 'process', _process)
    control = Supervisor(f.rt, f.lease, policy.signature(f.d._config.agents['claude']))

    def bind(dispatcher, name):
        control.rt = dispatcher._registry.get(name)
        return control

    monkeypatch.setattr(m, 'Binding', bind)
    f.control, f.slot = control, f.coordinator._workers['claude']
    return f


def test_the_open_leaves_a_cold_supervisor_without_a_checkpoint_alone(tmp_path, monkeypatch) -> None:
    f = _supervised(tmp_path, monkeypatch)
    f.control.status = _status('cold', None)  # nothing was ever opened under this launch

    assert f.coordinator.queue_foreground_open()['status'] == 'accepted'
    f.executor.run_all()

    assert 'wake' not in f.control.ops()
    assert (_row(f)['state'], _row(f)['reason'], _row(f)['last_result']) == ('cold', 'never_opened', 'blocked')

    f.control.calls, f.control.status = [], _status('hibernated')  # a sealed sleep of a real session
    f.slot._save(f.control, 'hibernated', CP, 'old')
    assert f.coordinator.queue_foreground_open()['status'] == 'accepted'
    f.executor.run_all()
    assert f.control.ops() == ['status', 'wake', 'status', 'publish', 'status', 'status']
    assert f.control.calls[1][1] == dict(checkpoint=CP)
    assert _row(f) == dict(name='claude', provider='claude', mode='auto', state='resident',
                           last_action='wake', last_result='ok')
    assert f.slot.resident is None and f.slot.control() is None
