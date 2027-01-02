"""The residency panel: a cached read-only status, and a manual sleep or wake that reuses each worker's own protected paths."""
from __future__ import annotations

from dataclasses import replace
import json
import os
import threading
from types import SimpleNamespace as NS

import pytest

from ccbd.services.dispatcher_runtime.residency import ResidencyCoordinator
from ccbd.services.dispatcher_runtime.residency_runtime.coordinator import BackoffPolicy
from ccbd.services.dispatcher_runtime.residency_runtime.interactive import InteractiveSlot, WakeFailed
from ccbd.services.dispatcher_runtime.residency_runtime import managed as m
from ccbd.services.dispatcher_runtime.residency_runtime import workers as w
from ccbd.services.dispatcher_runtime.residency_runtime.models import ResidencyReason
from ccbd.services.dispatcher_runtime.residency_runtime.panel import agent_payload, blocked_reason, safe_code
from ccbd.services.lifecycle import CcbdLifecycle, CcbdLifecycleStore
from provider_backends.omp import worker as omp_worker
from provider_backends.residency import policy, transport
from storage.atomic import atomic_write_json
from test_ccbd_residency import Clock, StubBudget, _NOW, _ask, _attach, _dispatcher, _install, _wait_until
from test_residency_managed import CP, _opening, _process, _rest, _status

HELD = dict(session_id='native', session_path='/example', leaf_id='leaf')
IDLE = NS(reason=ResidencyReason.IDLE, pending_count=0, summary_drift=False)
KEYS = dict(interactive=True, input_epoch=0, editor_busy=False)  # what a pane keyboard's probe adds


class Pane:
    """A scripted OMP pane worker: every operation is recorded and answered per the wire contract."""

    def __init__(self, phase='resident'):
        self.phase, self.calls, self.fail = phase, [], {}
        self.target = {}                      # what the launch binds for a cold pane's first session
        self.probe = {}                       # what the pane's probe adds: a keyboard, a draft, a busy state
        self.delivered = {}                   # what the publish hands over on top of it: the typeahead the worker held
        self.entered = self.release = None    # an answer the test holds open while it looks on

    def answer(self):
        if self.phase in ('cold', 'hibernated'):
            child = None if self.phase == 'cold' else 10
            return dict(phase=self.phase, child=child, born=555 if child else None)
        probe = dict(residency_version=1, pid=10, runtime_instance_id='instance', session_id='native',
                     leaf_id='leaf', session_path='/example', activity_epoch=1, branch_generation=0, state='idle')
        probe.update(self.probe)
        return dict(phase=self.phase, child=10, born=555, probe=probe)

    def checkpoint(self, cp):
        # A sealed checkpoint is answered as it is; a live probe seals what the history holds.
        return dict(cp) if set(cp) == {'session_id', 'session_path', 'leaf_id'} else dict(HELD)

    def call(self, op, *, commit=None, **fields):
        if self.entered is not None:
            self.entered.set()
            assert self.release.wait(5)
        if commit:
            commit()
        self.calls.append((op, fields))
        if op in self.fail:
            raise ConnectionError(self.fail[op])
        if op == 'status':
            return self.answer()
        if op == 'held':
            return dict(phase='hibernated', child=10, born=555, checkpoint=dict(HELD))
        if op == 'wake':
            self.phase = 'waking'
            return dict(phase='waking', child=10, born=555)
        if op == 'publish':
            self.phase = 'resident'
            self.probe = {**self.probe, **self.delivered}  # the keyboard opens with the typeahead the worker held
            return dict(phase='resident', child=10, born=555)
        if op == 'sleep':
            self.phase = 'hibernated'
            return dict(phase='hibernated', child=10, born=555)
        raise AssertionError(op)

    def ops(self):
        return [op for op, _ in self.calls]


class Supervisor:
    """A scripted non-OMP supervisor: every control operation is recorded and answered per the wire contract."""
    pid, born = 777, 444

    def __init__(self, rt, lease, digest):
        self.rt, self.lease, self.digest, self.mode = rt, lease, digest, 'auto'
        self.launch, self.socket, self.identity = 'launch', '/run/agent/control', {'launch': 'launch'}
        self.name, self.cwd = 'claude', '/ws/claude'
        self.calls, self.fail, self.native_bound, self.opened, self.opens = [], {}, False, {}, True
        self.status = _status('resident')

    def bound(self):
        return self.native_bound

    def call(self, op, *, commit=None, **fields):
        if commit:
            commit()
        self.calls.append((op, fields))
        if op in self.fail:
            raise transport.Refused(self.fail[op])
        if op == 'status':
            return self.status
        if op == 'wake':
            self.status = (_status('waking', fields['checkpoint'], **self.opened) if self.opens
                           else _opening(fields['checkpoint']))
            return _opening(fields['checkpoint'])
        if op == 'publish':
            self.status = _status('resident', self.status['checkpoint'], **self.opened)
            return self.status
        if op == 'sleep':
            self.status = dict(phase='hibernated', child=None, born=None, probe=_rest('hibernated', fields['checkpoint']),
                               checkpoint=fields['checkpoint'], detail='')
            return self.status
        raise AssertionError(op)

    def ops(self):
        return [op for op, _ in self.calls]


def _project(tmp_path, monkeypatch, name, mode, *, idle_summary=True):
    """One worker agent on a real dispatcher: only the worker itself is scripted.

    The guard, the lease and the dispatch-idle check are the real ones, so every
    path below stands behind exactly what production stands behind.
    """
    d, ctx = _dispatcher(tmp_path / name, name)
    d._residency.close()
    d._config.agents[name] = replace(d._config.agents[name], env={'CCB_RESIDENCY': mode})
    d._execution_service = NS(_starting={}, _polling={}, _active={}, _pending_replays={})
    rt = d._registry.get(name)
    lease = dict(generation=1, daemon_instance_id='daemon', ccbd_pid=os.getpid(), mount_state='mounted',
                 project_id=rt.project_id)
    d._layout.ccbd_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(d._layout.ccbd_lease_path, lease)
    # The scripted worker has no mailbox: an idle summary stands in for one unless the test wants the real store.
    if idle_summary:
        monkeypatch.setattr(w.resolve_stores(d).mailbox, 'load', lambda agent: NS(
            queue_depth=0, pending_reply_count=0, active_inbound_event_id=None, head_inbound_event_id=None))
    monkeypatch.setattr(omp_worker, 'process', _process)
    clock = Clock()
    coordinator, executor = _attach(d, monotonic=clock, host_budget=StubBudget(), project_budget=StubBudget())
    return NS(d=d, ctx=ctx, rt=rt, lease=lease, clock=clock, coordinator=coordinator, executor=executor,
              host=coordinator._host_budget, project=coordinator._project_budget)


def _omp(tmp_path, monkeypatch, *, idle_summary=True):
    f = _project(tmp_path, monkeypatch, 'omp', 'ondemand', idle_summary=idle_summary)
    control = Pane()
    binding = NS(pid=777, born=444, identity={'launch': 'launch'}, call=control.call, rt=f.rt, lease=f.lease,
                 digest=policy.signature(f.d._config.agents['omp']), checkpoint=control.checkpoint,
                 first_launch=lambda: control.target, cold_launch=lambda: control.target, ondemand=True)

    def bind(dispatcher, name):
        # Like the real binding, it is built from the registry's current runtime at every operation.
        binding.rt = dispatcher._registry.get(name)
        return binding

    monkeypatch.setattr(w, 'Binding', bind)
    f.control, f.binding, f.slot = control, binding, f.coordinator._workers['omp']
    return f


@pytest.fixture
def omp(tmp_path, monkeypatch):
    f = _omp(tmp_path, monkeypatch)
    yield f
    f.d._residency.close()


@pytest.fixture
def generic(tmp_path, monkeypatch):
    f = _project(tmp_path, monkeypatch, 'claude', 'auto')
    monkeypatch.setattr(transport, 'process', _process)
    monkeypatch.setattr(m, 'OPEN_POLL_S', 0)
    control = Supervisor(f.rt, f.lease, policy.signature(f.d._config.agents['claude']))

    def bind(dispatcher, name):
        control.rt = dispatcher._registry.get(name)  # the registry's current runtime, as the real binding reads it
        return control

    monkeypatch.setattr(m, 'Binding', bind)
    f.control, f.slot = control, f.coordinator._workers['claude']
    yield f
    f.d._residency.close()


def _row(f):
    return f.coordinator.panel('status')['agents'][0]


def _queue(f):
    """A queued task for the agent; the dispatcher alone must not start it."""
    f.d._execution_service = None
    job = f.d.submit(_ask(f.ctx, f.slot.name)).jobs[0]
    f.d._execution_service = NS(_starting={}, _polling={}, _active={}, _pending_replays={})
    return job


# --- status ---------------------------------------------------------------------------------


def test_status_is_a_cached_read_that_touches_no_worker(omp):
    f = omp
    assert f.coordinator.panel('status') == {
        'status': 'ok',
        'agents': [dict(name='omp', provider='omp', mode='ondemand', state='unknown')],
    }
    assert f.executor.submissions == [] and f.control.ops() == []


def test_an_ordinary_pane_is_always_and_is_never_woken_by_a_read(tmp_path):
    d, ctx = _dispatcher(tmp_path / 'repo', 'codex', 'claude')
    d._config.agents['claude'] = replace(d._config.agents['claude'], env={'CCB_RESIDENCY': 'auto'})
    coordinator, executor = _attach(d)
    rows = coordinator.panel('status')['agents']
    assert {row['name']: (row['mode'], row['state']) for row in rows} == {
        'codex': ('always', 'always'), 'claude': ('auto', 'unknown')}
    assert all(set(row) == {'name', 'provider', 'mode', 'state'} for row in rows)
    assert executor.submissions == []


def test_a_row_carries_a_reason_only_as_a_code():
    worker = NS(summary={'residency_state': 'wake_blocked', 'residency_reason': '/home/user/.ccb/lease.json'})
    slot = NS(manual=None, last_action=None, last_result=None, last_reason=None)
    assert agent_payload('omp', NS(provider='omp'), slot, worker) == dict(
        name='omp', provider='omp', mode='always', state='blocked')
    assert safe_code('dispatch_busy') == 'dispatch_busy' and safe_code('/x/y') is None and safe_code(None) is None
    assert blocked_reason(w.Blocked('lease_conflict')) == 'lease_conflict'
    assert blocked_reason(w.Blocked('/home/user/.ccb')) == 'Blocked'
    assert blocked_reason(OSError(5, 'Input/output error', '/x/y')) == 'OSError'


# --- OMP pane: manual wake ------------------------------------------------------------------


def test_manual_wake_restores_the_exact_checkpoint_and_claims_nothing(omp):
    f = omp
    f.control.phase = 'hibernated'
    f.slot._save(f.binding, 'hibernated', HELD, 'old')
    assert f.coordinator.panel('wake', 'omp') == {
        'status': 'accepted',
        'agents': [dict(name='omp', provider='omp', mode='ondemand', state='hibernated', pending='wake')],
    }
    assert f.control.ops() == []  # nothing ran on the caller's thread
    f.executor.run_all()
    assert f.control.ops() == ['status', 'wake', 'status', 'publish', 'status', 'status']
    assert f.control.calls[1][1] == dict(checkpoint=HELD)
    assert f.control.calls[3][1] == dict(checkpoint=HELD, pid=10)
    assert not f.slot.path.exists() and f.slot.ready is None and not f.slot.can_claim()
    assert f.coordinator.panel('status') == {
        'status': 'ok',
        'agents': [dict(name='omp', provider='omp', mode='ondemand', state='resident',
                        last_action='wake', last_result='ok')],
    }
    assert f.project.held == [] and f.host.held == []  # the wake answered to the budgets and released them


def test_manual_wake_opens_a_cold_pane_only_as_its_binding_allows(omp):
    f = omp
    f.control.phase = 'cold'
    assert f.coordinator.panel('wake', 'omp')['status'] == 'accepted'
    f.executor.run_all()
    assert f.control.ops() == ['status', 'wake', 'status', 'publish', 'status', 'status']
    assert f.control.calls[1][1] == dict(checkpoint=None) and f.control.calls[3][1] == dict(checkpoint=None, pid=10)
    assert f.slot.summary == dict(residency_state='resident', residency_reason=None)
    assert f.slot.ready is None and not f.slot.path.exists()

    f.control.phase, f.control.calls, f.control.target = 'cold', [], None  # history bound that cannot be restored
    assert f.coordinator.panel('wake', 'omp')['status'] == 'accepted'
    f.executor.run_all()
    assert 'wake' not in f.control.ops()
    assert _row(f) == dict(name='omp', provider='omp', mode='ondemand', state='cold',
                           reason='history_without_checkpoint', last_action='wake', last_result='blocked')


def test_manual_wake_answers_to_the_budgets_and_records_a_refusal(omp):
    f = omp
    f.control.phase = 'hibernated'
    f.slot._save(f.binding, 'hibernated', HELD, 'old')
    f.host.available = False
    assert f.coordinator.panel('wake', 'omp')['status'] == 'accepted'
    f.executor.run_all()
    assert 'wake' not in f.control.ops() and f.slot.path.exists()
    assert f.project.held == [] and f.host.held == []
    assert (_row(f)['state'], _row(f)['reason']) == ('hibernated', 'budget_busy')

    f.host.available, f.control.fail['wake'] = True, 'denied'
    f.coordinator.panel('wake', 'omp')
    f.executor.run_all()
    assert json.loads(f.slot.path.read_text(encoding='utf-8'))['phase'] == 'waking'  # kept for the next demand
    assert (_row(f)['state'], _row(f)['reason'], _row(f)['last_result']) == ('hibernated', 'ConnectionError', 'blocked')


def test_a_manual_wake_succeeds_with_the_draft_its_publish_delivered(omp):
    f = omp
    f.control.phase = 'hibernated'
    f.slot._save(f.binding, 'hibernated', HELD, 'old')
    f.control.delivered = dict(KEYS, editor_busy=True)  # the typeahead the worker held is delivered unsent
    assert f.coordinator.panel('wake', 'omp')['status'] == 'accepted'
    f.executor.run_all()
    assert f.control.ops() == ['status', 'wake', 'status', 'publish', 'status', 'status']
    assert _row(f) == dict(name='omp', provider='omp', mode='ondemand', state='resident', reason='draft_pending',
                           last_action='wake', last_result='ok')  # the wake succeeded; the idle watch sees the draft
    assert f.slot.ready is None and not f.slot.can_claim()


# --- OMP pane: manual sleep -----------------------------------------------------------------


def test_manual_sleep_skips_the_idle_window_and_nothing_else(omp):
    f = omp
    f.slot.observe(IDLE)  # a first idle sample: the automatic exit is still a whole idle window away
    assert f.control.ops() == ['status'] and f.slot.sample is not None
    assert f.coordinator.panel('sleep', 'omp')['agents'][0]['pending'] == 'sleep'
    f.executor.run_all()
    assert f.control.ops() == ['status', 'status', 'sleep', 'status', 'held']
    sent = f.control.calls[2][1]
    assert sent['checkpoint'] == HELD and sent['born'] == 555 and sent['before']['state'] == 'idle'
    assert json.loads(f.slot.path.read_text(encoding='utf-8')) == dict(
        binding=f.binding.identity, phase='hibernated', checkpoint=HELD, previous='instance')
    assert f.slot.summary == dict(residency_state='hibernated', residency_reason=None)
    assert f.slot.ready is None and not f.slot.can_claim()
    assert _row(f)['last_action'] == 'sleep' and _row(f)['last_result'] == 'ok'


def test_manual_sleep_keeps_the_dispatcher_quiet_check(omp):
    f = omp
    job = _queue(f)
    assert f.coordinator.panel('sleep', 'omp')['status'] == 'accepted'
    f.executor.run_all()
    assert 'sleep' not in f.control.ops()
    assert _row(f) == dict(name='omp', provider='omp', mode='ondemand', state='resident', reason='dispatch_busy',
                           last_action='sleep', last_result='blocked')
    assert f.slot.ready[1] == job.job_id  # the queued head still reaches the pane through the demand path


def test_manual_operations_on_a_pane_already_there_are_ok(omp):
    f = omp
    f.control.phase = 'hibernated'  # a lifecycle path settled it and dropped the record
    assert f.coordinator.panel('sleep', 'omp')['status'] == 'accepted'
    f.executor.run_all()
    assert f.control.ops() == ['status', 'held', 'status', 'held']
    assert json.loads(f.slot.path.read_text(encoding='utf-8')) == dict(
        binding=f.binding.identity, phase='hibernated', checkpoint=HELD, previous=None)
    assert _row(f)['state'] == 'hibernated' and _row(f)['last_result'] == 'ok'

    f.slot.path.unlink()
    f.control.phase = 'resident'
    assert f.coordinator.panel('wake', 'omp')['status'] == 'accepted'
    f.executor.run_all()
    assert f.control.ops() == ['status', 'held', 'status', 'held', 'status', 'status']
    assert f.slot.summary == dict(residency_state='resident', residency_reason=None) and f.slot.ready is None
    assert _row(f)['last_action'] == 'wake' and _row(f)['last_result'] == 'ok'


def test_manual_sleep_stands_behind_the_gate_and_a_closed_coordinator_refuses(omp):
    f = omp
    CcbdLifecycleStore(f.d._layout).save(CcbdLifecycle(
        project_id=f.ctx.project_id, desired_state='running', phase='stopping', generation=1, phase_started_at=_NOW))
    assert f.coordinator.panel('sleep', 'omp')['status'] == 'accepted'
    f.executor.run_all()
    assert f.control.ops() == []
    assert (_row(f)['reason'], _row(f)['last_result']) == ('dispatch_blocked', 'blocked')
    f.coordinator.close()
    assert f.coordinator.panel('sleep', 'omp')['reason'] == 'closed'
    assert f.coordinator.panel('wake', 'omp')['reason'] == 'closed'


def test_a_refusal_never_shows_more_than_a_code(omp, monkeypatch):
    f = omp
    for exc, reason in ((w.Blocked('/home/user/.ccb/lease.json'), 'Blocked'),
                        (OSError(5, 'Input/output error', '/x/y'), 'OSError')):
        def refuse(*args, _exc=exc, **kwargs):
            raise _exc

        monkeypatch.setattr(w, 'quiet', refuse)
        f.coordinator.panel('sleep', 'omp')
        f.executor.run_all()
        assert (_row(f)['reason'], _row(f)['last_result']) == (reason, 'blocked')
        assert 'home' not in json.dumps(_row(f)) and '/x/y' not in json.dumps(_row(f))
    assert 'sleep' not in f.control.ops()


def test_manual_sleep_is_refused_over_a_draft_until_it_is_gone(omp):
    f = omp
    for draft in (dict(KEYS, editor_busy=True), dict(KEYS, state='blocked', reason='editor_draft')):
        f.control.probe = draft  # typeahead the worker still holds, then the draft sitting in the native editor
        assert f.coordinator.panel('sleep', 'omp')['status'] == 'accepted'
        f.executor.run_all()
        assert 'sleep' not in f.control.ops()
        assert _row(f) == dict(name='omp', provider='omp', mode='ondemand', state='resident', reason='draft_pending',
                               last_action='sleep', last_result='blocked')
    f.control.probe = dict(KEYS)
    f.coordinator.panel('sleep', 'omp')
    f.executor.run_all()
    assert f.control.ops()[-3:] == ['sleep', 'status', 'held'] and _row(f)['last_result'] == 'ok'


# --- serialization --------------------------------------------------------------------------


def test_a_manual_operation_runs_on_the_agents_own_key_serialized_with_hints(omp):
    f = omp
    coordinator = _install(f.d, ResidencyCoordinator(f.d, project_budget=StubBudget(), host_budget=StubBudget()))
    f.coordinator = coordinator
    f.control.entered, f.control.release = threading.Event(), threading.Event()
    assert coordinator.panel('sleep', 'omp')['status'] == 'accepted'
    assert f.control.entered.wait(5)  # the run holds the pane's first status answer
    assert _row(f)['pending'] == 'sleep'
    assert coordinator.panel('wake', 'omp')['status'] == 'blocked'
    assert coordinator.panel('wake', 'omp')['reason'] == 'busy'
    coordinator.notify('omp')  # a hint behind the running key: one rerun, never a run beside it
    f.control.release.set()
    _wait_until(lambda: _row(f).get('last_result') == 'ok')
    _wait_until(lambda: not coordinator.stats()['worker_alive'])
    assert f.control.ops() == ['status', 'sleep', 'status', 'held', 'status', 'held']
    assert _row(f)['state'] == 'hibernated' and 'pending' not in _row(f)


# --- manual wake and real demand ------------------------------------------------------------


def test_a_manual_wake_never_claims_and_leaves_queued_demand_to_the_demand_path(omp):
    f = omp
    f.control.phase = 'hibernated'
    f.slot._save(f.binding, 'hibernated', HELD, 'old')
    job = _queue(f)
    assert f.coordinator.panel('wake', 'omp')['status'] == 'accepted'
    f.executor.run_all()
    assert f.control.ops() == ['status', 'status', 'wake', 'status', 'publish', 'status']
    assert (_row(f)['reason'], _row(f)['last_action'], _row(f)['last_result']) == ('dispatch_busy', 'wake', 'blocked')
    assert f.slot.ready[1] == job.job_id  # claimed by the demand path alone


def test_demand_after_a_manual_wake_claims_the_resident_pane_without_another_wake(omp):
    f = omp
    f.control.phase = 'cold'
    f.coordinator.panel('wake', 'omp')
    f.executor.run_all()
    assert f.slot.ready is None and f.slot.summary['residency_state'] == 'resident'
    job = _queue(f)
    f.executor.run_all()  # the admission hint
    assert f.slot.ready[1] == job.job_id and f.control.ops().count('wake') == 1


def test_a_resident_draft_holds_the_queued_head_and_claims_nothing(omp):
    f = omp
    f.control.probe = dict(KEYS, editor_busy=True)
    job = _queue(f)
    f.executor.run_all()
    assert f.control.ops() == ['status']
    assert not f.slot.can_claim(job.job_id) and f.slot.ready is None
    assert _row(f) == dict(name='omp', provider='omp', mode='ondemand', state='blocked', reason='draft_pending')
    assert f.executor.delayed == {'omp': 1.0}  # waited for as a busy resident
    f.control.probe = dict(KEYS)  # sent, or cleared
    f.executor.release_backoff()
    f.executor.run_all()
    assert f.slot.ready[1] == job.job_id and f.slot.can_claim(job.job_id)


def test_a_draft_delivered_at_publish_holds_the_queued_head_without_failing_the_launch(tmp_path, monkeypatch):
    f = _omp(tmp_path, monkeypatch)
    coordinator, executor = _attach(f.d, monotonic=f.clock, host_budget=StubBudget(), project_budget=StubBudget(),
                                    backoff=BackoffPolicy(max_failures=1))
    f.coordinator, f.executor, f.slot = coordinator, executor, coordinator._workers['omp']
    f.control.phase = 'hibernated'
    f.slot._save(f.binding, 'hibernated', HELD, 'old')
    f.control.delivered = dict(KEYS, editor_busy=True)  # the user typed while the pane was waking
    job = _queue(f)
    executor.run_all()
    assert f.control.ops() == ['status', 'wake', 'status', 'publish', 'status']
    assert f.slot.ready is None and not f.slot.can_claim(job.job_id) and not f.slot.path.exists()
    assert _row(f) == dict(name='omp', provider='omp', mode='ondemand', state='blocked', reason='draft_pending')
    executor.release_backoff()
    executor.run_all()  # still held: waited for as a busy resident, never parked as a failed launch
    assert not f.slot.can_claim(job.job_id) and executor.delayed == {'omp': 2.0}
    f.control.probe = dict(KEYS)  # sent, or cleared
    executor.release_backoff()
    executor.run_all()
    assert f.slot.ready[1] == job.job_id and f.slot.can_claim(job.job_id)
    assert f.control.ops().count('wake') == 1 and not f.slot.path.exists()
    f.d._residency.close()


# --- timing from [residency] ----------------------------------------------------------------


def test_project_timing_drives_the_idle_exit_and_the_defaults_stand_without_it(omp, monkeypatch):
    f = omp
    monkeypatch.setattr(w, 'quiet', lambda *args: None)  # the dispatch window is the wall clock's; this is the slot's
    assert (f.slot.idle_s, f.slot.probe_interval) == (1800, 30)
    f.slot.observe(IDLE)
    f.clock.now += 1799
    f.slot.observe(IDLE)
    assert 'sleep' not in f.control.ops()
    f.clock.now += 1
    f.slot.observe(IDLE)
    assert f.control.ops()[-1] == 'sleep'  # exactly idle_s after the first idle sample
    f.slot.path.unlink()

    object.__setattr__(f.d._config, 'residency', NS(idle_s=60, probe_interval_s=7))
    coordinator, executor = _attach(f.d, monotonic=f.clock, host_budget=StubBudget(), project_budget=StubBudget())
    f.control.phase, f.control.calls = 'resident', []
    slot = coordinator._workers['omp']
    assert (slot.idle_s, slot.probe_interval) == (60, 7)
    slot.observe(IDLE)
    assert slot.due(f.clock.now + 6) is False and slot.due(f.clock.now + 7) is True
    f.clock.now += 59
    slot.observe(IDLE)
    assert 'sleep' not in f.control.ops()
    f.clock.now += 1
    slot.observe(IDLE)
    assert f.control.ops()[-1] == 'sleep' and slot.summary['residency_state'] == 'hibernated'


# --- refusals at the panel ------------------------------------------------------------------


def test_panel_refuses_what_no_worker_could_do(tmp_path):
    d, ctx = _dispatcher(tmp_path / 'repo', 'codex', 'claude')
    d._config.agents['claude'] = replace(d._config.agents['claude'], env={'CCB_RESIDENCY': 'auto'})
    coordinator, executor = _attach(d)
    for action, agent, reason in (('wake', 'nobody', 'unknown_agent'), ('wake', '', 'unknown_agent'),
                                  ('wake', None, 'unknown_agent'), ('sleep', 'codex', 'not_worker'),
                                  ('wake', 'codex', 'not_worker'), ('restart', 'claude', 'invalid_action'),
                                  (None, 'claude', 'invalid_action')):
        answer = coordinator.panel(action, agent)
        assert (answer['status'], answer['reason']) == ('blocked', reason), (action, agent)
    assert executor.submissions == []
    assert coordinator.panel('wake', ' Claude ')['status'] == 'accepted'  # matched the way the dispatcher matches names
    assert {row['name']: row.get('pending') for row in coordinator.panel('status')['agents']} == {
        'codex': None, 'claude': 'wake'}


# --- generic (non-OMP) worker ---------------------------------------------------------------


def test_generic_worker_wakes_and_sleeps_through_its_own_protected_path(generic):
    f = generic
    f.control.status = _status('hibernated')
    f.slot._save(f.control, 'hibernated', CP, 'old')
    assert f.coordinator.panel('wake', 'claude')['status'] == 'accepted'
    f.executor.run_all()
    assert f.control.ops() == ['status', 'wake', 'status', 'publish', 'status', 'status']
    assert f.control.calls[1][1] == dict(checkpoint=CP) and f.control.calls[3][1] == dict(checkpoint=CP, pid=10)
    assert not f.slot.path.exists() and f.slot.ready is None and f.slot.resident is None and f.slot.control() is None
    assert _row(f) == dict(name='claude', provider='claude', mode='auto', state='resident',
                           last_action='wake', last_result='ok')

    f.control.calls.clear()
    f.coordinator.panel('sleep', 'claude')
    f.executor.run_all()
    assert f.control.ops() == ['status', 'sleep', 'status']
    assert f.control.calls[1][1] == dict(before=_status()['probe'], born=555, checkpoint=CP)
    assert json.loads(f.slot.path.read_text(encoding='utf-8')) == dict(
        binding=f.control.identity, phase='hibernated', checkpoint=CP, previous='instance')
    assert _row(f) == dict(name='claude', provider='claude', mode='auto', state='hibernated',
                           last_action='sleep', last_result='ok')


def test_generic_manual_sleep_refused_by_the_supervisor_leaves_the_instance_resident(generic):
    f = generic
    f.control.fail['sleep'] = 'task_unacked'
    f.coordinator.panel('sleep', 'claude')
    f.executor.run_all()
    assert (_row(f)['state'], _row(f)['reason'], _row(f)['last_result']) == ('resident', 'Refused', 'blocked')
    assert not f.slot.path.exists()  # the same instance survived the refused exit


def test_generic_manual_wake_refuses_what_it_may_not_open(generic):
    f = generic
    f.control.status = _status('blocked')
    assert f.coordinator.panel('wake', 'claude')['status'] == 'accepted'
    f.executor.run_all()
    assert f.control.ops() == ['status', 'status']
    assert (_row(f)['state'], _row(f)['reason'], _row(f)['last_result']) == ('blocked', 'worker_blocked', 'blocked')

    f.control.status, f.control.calls, f.control.native_bound = _status('cold', None), [], True
    f.coordinator.panel('wake', 'claude')
    f.executor.run_all()
    assert 'wake' not in f.control.ops()
    assert (_row(f)['reason'], _row(f)['last_result']) == ('history_without_checkpoint', 'blocked')


# --- an agent that was never routed anything -----------------------------------------------


def test_manual_wake_of_a_never_routed_pane_is_proved_empty_by_the_ledger(tmp_path, monkeypatch):
    f = _omp(tmp_path, monkeypatch, idle_summary=False)
    f.control.phase = 'cold'
    assert not f.d._layout.agent_mailbox_path('omp').exists()
    assert f.coordinator.panel('wake', 'omp')['status'] == 'accepted'
    f.executor.run_all()
    assert f.control.ops() == ['status', 'wake', 'status', 'publish', 'status', 'status']
    assert _row(f)['last_result'] == 'ok'
    f.coordinator.panel('sleep', 'omp')  # and back to sleep on the same proof
    f.executor.run_all()
    assert f.control.ops()[-3:] == ['sleep', 'status', 'held'] and _row(f)['last_result'] == 'ok'


def test_an_absent_summary_is_quiet_only_when_the_ledger_agrees(tmp_path, monkeypatch):
    f = _omp(tmp_path, monkeypatch, idle_summary=False)
    idle = replace(f.rt, dispatch_idle_since='2026-01-01T00:00:00+00:00')
    with pytest.raises(w.Blocked, match='mailbox_pending'):
        w.quiet(f.d, 'omp', idle, 0)  # the automatic exit keeps demanding the summary
    w.quiet(f.d, 'omp', idle, 0, never_routed=True)  # nothing was ever routed: the ledger proves it

    job = _queue(f)  # one routed event; its derived summary is then lost
    f.d.cancel(job.job_id)
    assert f.d._layout.agent_mailbox_path('omp').exists()
    f.d._layout.agent_mailbox_path('omp').unlink()
    with pytest.raises(w.Blocked, match='ledger_pending'):
        w.quiet(f.d, 'omp', idle, 0, never_routed=True)  # history without a summary is drift, not emptiness
    f.d._layout.agent_mailbox_path('omp').write_text('{', encoding='utf-8')
    with pytest.raises(ValueError):
        w.quiet(f.d, 'omp', idle, 0, never_routed=True)  # an unreadable summary is never absent
    with pytest.raises(ValueError):
        w.quiet(f.d, 'omp', idle, 0)


def _ledger_proof(monkeypatch, arrive=None):
    """The real ``quiet`` under the slot's own name, the dispatch window left to the wall clock: the clock here
    drives the slot's. ``arrive`` runs once the first proof has passed, before the one at commit."""
    real, seen = w.quiet, []

    def quiet(d, name, rt, delay, *, never_routed=False):
        seen.append(never_routed)
        real(d, name, rt, 0, never_routed=never_routed)
        if arrive is not None and len(seen) == 1:
            arrive()

    monkeypatch.setattr(w, 'quiet', quiet)
    return seen


@pytest.mark.parametrize('probe,proofs,outcome', [
    (dict(KEYS), [True, True], 'sleep'),  # a pane keyboard: what was typed routed nothing, and the ledger agrees
    ({}, [False], 'mailbox_pending'),  # a mailbox-only pane owes its summary: refused at the seal, before any commit
])
def test_the_automatic_exit_of_an_interactive_pane_is_proved_against_the_ledgers_twice(tmp_path, monkeypatch, probe,
                                                                                       proofs, outcome):
    f = _omp(tmp_path, monkeypatch, idle_summary=False)
    seen = _ledger_proof(monkeypatch)
    f.control.probe = dict(probe)
    f.slot.observe(IDLE)
    f.clock.now += 1800
    f.slot.observe(IDLE)
    assert seen == proofs  # when the exit is sealed, and again under the dispatcher lock
    if outcome == 'sleep':
        assert f.control.ops() == ['status', 'status', 'sleep']
        assert f.slot.summary == dict(residency_state='hibernated', residency_reason=None)
    else:
        assert 'sleep' not in f.control.ops()
        assert f.slot.summary == dict(residency_state='resident', residency_reason='mailbox_pending')


def test_an_arrival_between_the_proof_and_the_exit_revokes_it(tmp_path, monkeypatch):
    f = _omp(tmp_path, monkeypatch, idle_summary=False)
    seen = _ledger_proof(monkeypatch, arrive=lambda: f.d._state.enqueue('omp', 'late'))
    f.control.probe = dict(KEYS)
    f.slot.observe(IDLE)
    f.clock.now += 1800
    f.slot.observe(IDLE)
    assert seen == [True, True] and 'sleep' not in f.control.ops()
    assert f.slot.summary == dict(residency_state='resident', residency_reason='dispatch_busy')
    assert not f.slot.path.exists()


# --- a supervised opening that outlasts one attempt -----------------------------------------


def test_generic_manual_wake_stays_pending_while_the_acknowledged_opening_is_under_way(generic, monkeypatch):
    f = generic
    monkeypatch.setattr(m, 'OPEN_WAIT_S', 0)
    f.control.status, f.control.opens = _status('cold', None), False  # acknowledged, child still opening
    assert f.coordinator.panel('wake', 'claude')['status'] == 'accepted'
    f.executor.run_all()
    assert f.control.ops() == ['status', 'wake', 'status', 'status']
    assert _row(f)['pending'] == 'wake' and 'last_result' not in _row(f)
    assert f.executor.delayed == {'claude': 1.0}
    f.control.opens, f.control.status = True, _status('waking', CP)  # the child is there
    f.executor.release_backoff()
    f.executor.run_all()
    assert f.control.ops().count('wake') == 1 and 'publish' in f.control.ops()  # waited for, never repeated
    assert _row(f) == dict(name='claude', provider='claude', mode='auto', state='resident',
                           last_action='wake', last_result='ok')
    assert f.executor.delayed == {}


def test_generic_manual_wake_gives_up_at_the_opening_limit_without_repeating_the_wake(generic, monkeypatch):
    f = generic
    monkeypatch.setattr(m, 'OPEN_WAIT_S', 0)
    f.control.status, f.control.opens = _status('cold', None), False
    f.coordinator.panel('wake', 'claude')
    f.executor.run_all()
    assert _row(f)['pending'] == 'wake'
    f.clock.now += m.OPEN_LIMIT_S
    f.executor.release_backoff()
    f.executor.run_all()
    assert 'pending' not in _row(f)
    assert (_row(f)['reason'], _row(f)['last_result']) == ('wake_stalled', 'blocked')
    assert f.control.ops().count('wake') == 1 and f.executor.delayed == {}


def test_generic_manual_wake_gives_up_on_an_instance_that_never_becomes_ready(generic, monkeypatch):
    f = generic
    monkeypatch.setattr(m, 'OPEN_WAIT_S', 0)
    f.control.status = _status('cold', None)
    f.control.opened = dict(idle=False, reason='starting')  # open, but never idle: nothing is published
    f.coordinator.panel('wake', 'claude')
    f.executor.run_all()
    assert _row(f)['pending'] == 'wake' and 'publish' not in f.control.ops()
    f.clock.now += m.OPEN_LIMIT_S
    f.executor.release_backoff()
    f.executor.run_all()
    assert 'pending' not in _row(f)
    assert (_row(f)['last_action'], _row(f)['last_result']) == ('wake', 'blocked')
    assert f.control.ops().count('wake') == 1 and 'publish' not in f.control.ops()


def test_project_timing_reaches_the_generic_slot_too(generic):
    f = generic
    assert (f.slot.idle_s, f.slot.probe_interval) == (1800, 30)
    object.__setattr__(f.d._config, 'residency', NS(idle_s=60, probe_interval_s=7))
    coordinator, executor = _attach(f.d, monotonic=f.clock, host_budget=StubBudget(), project_budget=StubBudget())
    slot = coordinator._workers['claude']
    assert isinstance(slot, m.ManagedSlot)
    assert (slot.idle_s, slot.probe_interval) == (60, 7)
    assert slot.next_probe == f.clock.now
    slot.observe(IDLE)
    assert slot.next_probe == f.clock.now + 7 and slot.summary['residency_state'] == 'resident'


def test_native_idle_deadline_precedes_the_periodic_probe(omp, monkeypatch):
    f = omp
    f.d._config.agents['omp'] = replace(f.d._config.agents['omp'], env={})
    slot = InteractiveSlot(f.coordinator, 'omp')
    slot.idle_s, slot.probe_interval = 10, 30
    probe = dict(runtime_instance_id='one', session_id='native', leaf_id='leaf',
                 branch_generation=0, activity_epoch=0, terminal_input_epoch=0)
    monkeypatch.setattr(slot, '_guard', lambda: None)
    monkeypatch.setattr(slot, '_binding', lambda: None)
    monkeypatch.setattr(slot, '_load', lambda binding: None)
    monkeypatch.setattr(slot, '_idle', lambda binding: (probe, []))
    calls = []
    monkeypatch.setattr(slot, '_sleep', lambda *args: calls.append(f.clock.now))

    first_idle = f.clock.now
    slot.observe(IDLE)
    assert slot.next_probe == first_idle + 10
    f.clock.now += 10
    probe['terminal_input_epoch'] += 1
    slot.observe(IDLE)
    assert not calls and slot.next_probe == first_idle + 20
    f.clock.now += 10
    slot.observe(IDLE)
    assert calls == [first_idle + 20]


def test_native_manual_wake_expedites_old_backoff_and_confirms_promptly(omp, monkeypatch):
    f = omp
    slot = InteractiveSlot(f.coordinator, 'omp')
    f.coordinator._workers['omp'] = slot
    observed = []

    def activate(_observation):
        observed.append(f.clock.now)
        if len(observed) == 1:
            slot._save({}, 'waking')
        if len(observed) < 4:
            raise w.NativeBusy('wake_in_progress')

    monkeypatch.setattr(slot, 'activate', activate)
    monkeypatch.setattr(slot, 'observe', lambda _observation: None)
    assert f.executor.submit('omp', delay_s=30)
    assert f.coordinator.panel('wake', 'omp')['status'] == 'accepted'
    assert f.executor.due == ['omp'] and not f.executor.delayed
    f.executor.run_all()
    assert _row(f)['pending'] == 'wake' and f.executor.delayed == {'omp': 0.25}
    f.clock.now += 0.25
    f.executor.release_backoff()
    f.executor.run_all()
    assert len(observed) == 2 and f.executor.delayed == {'omp': 0.25}
    f.clock.now += 5
    f.executor.release_backoff()
    f.executor.run_all()
    assert f.executor.delayed == {'omp': 1.0}
    f.executor.release_backoff()
    f.executor.run_all()
    assert len(observed) == 4 and _row(f)['last_result'] == 'ok'


# --- a native opening's cached presentation, and a named restart's admission -----------------


def _native(f, monkeypatch, activate):
    """The project's one agent bound to a real interactive slot; only its pane operations are scripted."""
    slot = InteractiveSlot(f.coordinator, 'omp')
    f.coordinator._workers['omp'] = slot
    monkeypatch.setattr(slot, 'activate', activate)
    monkeypatch.setattr(slot, 'observe', lambda _observation: None)
    return slot


def test_a_native_opening_past_its_deadline_is_wake_timeout_until_a_question_is_verified_or_a_new_one_starts(
        omp, monkeypatch):
    f = omp
    probes = []

    def activate(_observation):
        probes.append(f.clock.now)
        if len(probes) == 1:
            slot._save({}, 'waking')  # the opening starts here, and its deadline with it
        slot._wake_pending('wake_in_progress')  # what the slot's own probe of the standing opening found
        raise w.NativeBusy('wake_in_progress')

    slot = _native(f, monkeypatch, activate)
    assert f.coordinator.panel('wake', 'omp')['status'] == 'accepted'
    f.executor.run_all()
    assert probes == [f.clock.now] and _row(f)['pending'] == 'wake'
    assert f.coordinator.observation_for('omp')['residency_state'] == 'waking'
    f.clock.now += m.OPEN_LIMIT_S  # nothing opened and no question was verified within the limit
    f.executor.release_backoff()
    f.executor.run_all()
    assert len(probes) == 2 and 'pending' not in _row(f)
    assert _row(f) == dict(name='omp', provider='omp', mode='always', state='wake_timeout', reason='wake_timeout',
                           last_action='wake', last_result='blocked')
    assert 'action' not in _row(f)  # the record is still waking: asking again would open nothing new
    assert f.coordinator.observation_for('omp')['residency_state'] == 'wake_timeout'
    slot._wake_pending('wake_in_progress')  # the periodic probe meets the same opening: never back to waking
    assert _row(f)['state'] == 'wake_timeout'
    slot._wake_pending('awaiting_user')  # the question is verified after all
    assert _row(f)['state'] == 'awaiting_user' and 'action' not in _row(f)
    slot._failure(w.Blocked('resume_mismatch'))  # a safety proof refused while the opening stands
    assert (_row(f)['state'], _row(f)['reason']) == ('wake_blocked', 'resume_mismatch') and 'action' not in _row(f)
    slot._failure(w.Blocked('wake_failed'))  # unproved while the opening stands: fenced, not a retryable failure
    assert (_row(f)['state'], _row(f)['reason']) == ('wake_blocked', 'wake_failed') and 'action' not in _row(f)
    slot.wake.reset()
    slot._failure(WakeFailed())  # confirmed after the rollback to sleep was written
    assert _row(f) == dict(name='omp', provider='omp', mode='always', state='wake_failed', reason='wake_failed',
                           action='wake', last_action='wake', last_result='blocked')
    slot._phase('hibernated')  # an ordinary probe of the parked pane keeps the failure on show
    assert _row(f)['state'] == 'wake_failed'
    slot._save({}, 'waking')  # a fresh opening
    assert _row(f) == dict(name='omp', provider='omp', mode='always', state='waking')


def test_a_named_restart_admits_only_the_bound_interactive_workers_wake_while_its_slot_is_idle(omp, monkeypatch):
    f = omp
    assert f.coordinator.interactive_worker('omp') is None  # a legacy worker owns this pane: nothing wakes in place
    assert f.coordinator.interactive_worker('nobody') is None
    calls = []
    slot = _native(f, monkeypatch, lambda _observation: calls.append(f.clock.now))
    worker = f.coordinator.interactive_worker('omp')
    assert worker is slot and f.executor.submissions == []  # the capture schedules nothing
    assert f.coordinator.queue_retained_wake('omp', object()) == 'generation_changed'
    assert f.coordinator.queue_retained_wake('nobody', slot) == 'unknown_agent'
    assert f.executor.submissions == [] and 'pending' not in _row(f)
    assert f.coordinator.queue_retained_wake('omp', slot) is None
    assert f.executor.submissions == [('omp', 0.0)] and _row(f)['pending'] == 'wake'
    assert f.coordinator.queue_retained_wake('omp', slot) == 'busy'  # a hotkey wake or a restart already owes it
    assert f.coordinator.panel('wake', 'omp')['reason'] == 'busy'
    f.executor.run_all()  # the wake runs on the agent's own key, never on the caller's thread
    assert calls == [f.clock.now]
    assert _row(f) == dict(name='omp', provider='omp', mode='always', state='unknown',
                           last_action='wake', last_result='ok')
    f.coordinator.close()
    assert f.coordinator.interactive_worker('omp') is None
    assert f.coordinator.queue_retained_wake('omp', slot) == 'closed'


def test_a_refused_wake_is_withdrawn_only_by_the_opening_it_gave_up_on(omp):
    f = omp
    slot = f.coordinator._slots['omp']
    slot.last_action, slot.last_result, slot.last_reason, slot.last_attempt = 'wake', 'blocked', 'wake_timeout', 3
    f.coordinator._opening_over('omp', 2)  # an older opening is not the one the refusal is about
    f.coordinator._opening_over('omp', 4)  # nor a newer one
    assert _row(f) == dict(name='omp', provider='omp', mode='ondemand', state='unknown', reason='wake_timeout',
                           last_action='wake', last_result='blocked')
    f.coordinator._opening_over('omp', 3)  # published late, or replaced: the very opening it gave up on
    assert _row(f) == dict(name='omp', provider='omp', mode='ondemand', state='unknown')


def test_a_legacy_workers_refused_wake_is_blocked_while_a_native_one_keeps_its_own_presentation(omp, monkeypatch):
    f = omp
    f.slot.summary = {'residency_state': 'wake_blocked', 'residency_reason': 'history_changed'}
    assert f.coordinator.observation_for('omp')['residency_state'] == 'blocked' and _row(f)['state'] == 'blocked'
    slot = _native(f, monkeypatch, lambda _observation: None)
    slot.wake.started_at = f.clock.now
    slot._failure(w.Blocked('history_changed'))
    assert f.coordinator.observation_for('omp')['residency_state'] == 'wake_blocked'
    assert (_row(f)['state'], _row(f)['reason']) == ('wake_blocked', 'history_changed')
