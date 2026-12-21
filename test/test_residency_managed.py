"""Daemon side of the non-OMP residency supervisor: selection, claim, wake, sleep and failure budget."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import threading
from types import SimpleNamespace as NS

import pytest

from agents.models import AgentState
from ccbd import worker_lifecycle as wl
from ccbd.api_models import TargetKind
from ccbd.services import runtime as runtime_module
from ccbd.services.dispatcher_runtime.lifecycle_start_runtime.queue import _inspect_draft
from ccbd.services.dispatcher_runtime.residency_runtime import managed as m
from ccbd.services.dispatcher_runtime.residency_runtime import workers as w
from ccbd.services.dispatcher_runtime.residency_runtime.coordinator import BackoffPolicy
from ccbd.services.dispatcher_runtime.residency_runtime.models import ResidencyReason
from ccbd.services.dispatcher_runtime.runtime_state import sync_runtime
from provider_backends.omp import worker as omp_worker
from provider_backends.residency import transport
from provider_core.pathing import session_filename_for_agent
from storage.atomic import atomic_write_json
from test_ccbd_lifecycle_start_gates import _draft_harness
from test_ccbd_residency import StubBudget, _ask, _attach, _dispatcher

POLICY = NS(supported=lambda provider: provider == 'claude',
            mode=lambda spec: spec.env.get('CCB_RESIDENCY', 'always'), signature=lambda spec: 'sig-' + spec.name)
# pid -> (ppid, starttime): 777 is the supervisor, 10 its provider child.
PROCESSES = {777: (1, 444), 10: (777, 555)}
CP = dict(session_id='native', revision='rev', session_path='/example', leaf_id='leaf')
IDLE = NS(reason=ResidencyReason.IDLE, pending_count=0, summary_drift=False)


def _process(pid):
    try:
        return PROCESSES[pid]
    except KeyError:
        raise ProcessLookupError from None


def _rest(phase, cp=None):
    return dict(session_id=cp['session_id'] if cp else '', revision=cp['revision'] if cp else '', idle=False,
                reason=phase, pid=None, runtime_instance_id='')


def _opening(cp):
    return dict(phase='waking', child=None, born=None, probe=_rest('waking', cp), checkpoint=cp, detail='')


def _status(phase='resident', cp=CP, **probe):
    """One supervisor answer shaped exactly like the wire contract."""
    if phase in ('cold', 'blocked'):
        return dict(phase=phase, child=None, born=None, probe=_rest(phase), checkpoint=None, detail='')
    if phase == 'hibernated':
        return dict(phase='hibernated', child=None, born=None, probe=_rest('hibernated', cp), checkpoint=cp, detail='')
    live = dict(session_id=cp['session_id'] if cp else 'native', revision=cp['revision'] if cp else 'rev', idle=True,
                reason='idle', pid=10, runtime_instance_id='instance', session_path='/example', leaf_id='leaf')
    live.update(probe)
    return dict(phase=phase, child=10, born=555, probe=live, checkpoint=cp, detail='')


class FakeBinding:
    """A scripted supervisor: every control operation is recorded and answered per the contract."""
    pid, born = 777, 444

    def __init__(self, rt, lease, launch='launch'):
        self.rt, self.lease, self.launch = rt, lease, launch
        self.provider = rt.provider
        self.socket, self.identity = '/run/claude/control', {'launch': launch}
        self.name, self.cwd = 'claude', '/ws/claude'
        self.digest, self.mode = POLICY.signature(NS(name='claude')), 'auto'
        self.calls, self.script, self.fail = [], [], {}
        self.status, self.opened_probe, self.native_bound = _status('cold', None), {}, False

    def bound(self):
        return self.native_bound

    def call(self, op, *, commit=None, **fields):
        if commit:
            commit()
        self.calls.append((op, fields))
        if op in self.fail:
            raise transport.Refused(self.fail[op])
        if op == 'status':
            return self.script.pop(0) if self.script else self.status
        if op == 'wake':
            self.status = _status('waking', fields['checkpoint'], **self.opened_probe)
            return _opening(fields['checkpoint'])
        if op == 'publish':
            self.status = _status('resident', self.status['checkpoint'], **self.opened_probe)
            return self.status
        if op == 'sleep':
            self.status = dict(phase='hibernated', child=None, born=None, probe=_rest('hibernated', fields['checkpoint']),
                               checkpoint=fields['checkpoint'], detail='')
            return self.status
        raise AssertionError(op)

    def ops(self):
        return [op for op, _ in self.calls]


@pytest.fixture
def fx(tmp_path, monkeypatch):
    d, ctx = _dispatcher(tmp_path / 'fx', 'claude')
    d._residency.close()
    d._config.agents['claude'] = replace(d._config.agents['claude'], env={'CCB_RESIDENCY': 'auto'})
    d._execution_service = NS(_starting={}, _polling={}, _active={}, _pending_replays={})
    monkeypatch.setattr(m, '_policy', lambda: POLICY)
    monkeypatch.setattr(m, 'OPEN_POLL_S', 0)
    monkeypatch.setattr(transport, 'process', _process)
    monkeypatch.setattr(omp_worker, 'process', _process)
    rt = d._registry.get('claude')
    lease = dict(generation=1, daemon_instance_id='daemon', ccbd_pid=1, mount_state='mounted',
                 project_id=rt.project_id)
    d._layout.ccbd_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(d._layout.ccbd_lease_path, lease)
    binding = FakeBinding(rt, lease)
    def bind(dispatcher, name):
        # Like the real binding, it is built at each observation from the registry's current runtime.
        binding.rt = dispatcher._registry.get('claude')
        return binding

    monkeypatch.setattr(m, 'Binding', bind)
    clock = [0]
    owner = NS(_dispatcher=d, _closed=False, _monotonic=lambda: clock[0], _lock=threading.Lock())
    slot = m.ManagedSlot(owner, 'claude')
    yield NS(d=d, ctx=ctx, slot=slot, binding=binding, clock=clock, rt=rt)
    d._residency.close()


def _head(f):
    """A queued request for the agent; the dispatcher alone must not start it."""
    f.d._execution_service = None
    job = f.d.submit(_ask(f.ctx, 'claude')).jobs[0]
    return job, NS(head=m.scan_demand(f.d, 'claude').head)


# --- selection and unknown instances --------------------------------------------------------


@pytest.mark.parametrize('env,provider,expected', [
    ({'CCB_RESIDENCY': 'auto'}, 'claude', True), ({'CCB_RESIDENCY': 'ondemand'}, 'claude', True),
    ({'CCB_RESIDENCY': 'always'}, 'claude', False), ({}, 'claude', False),
    ({'CCB_RESIDENCY': 'auto'}, 'omp', False), ({'CCB_RESIDENCY': 'auto'}, 'codex', False),
])
def test_policy_selects_only_a_supported_non_always_mode(fx, env, provider, expected):
    fx.d._config.agents['claude'] = replace(fx.d._config.agents['claude'], env=env, provider=provider)
    assert m.selected(fx.d, 'claude') is expected
    assert m.supported(provider) is (provider == 'claude')


def test_invalid_mode_is_a_config_error_and_selects_nothing(fx, monkeypatch):
    def mode(spec):
        raise ValueError('invalid CCB_RESIDENCY')

    monkeypatch.setattr(m, '_policy', lambda: NS(supported=lambda provider: True, mode=mode, signature=str))
    assert m.selected(fx.d, 'claude') is False
    assert m.retained(fx.d, 'claude') is False


def test_worker_instance_or_foreign_record_blocks_an_unselected_agent(fx):
    layout = fx.d._layout
    sidecar = layout.ccb_dir / session_filename_for_agent('claude', 'claude')
    record = layout.agent_dir('claude') / 'hibernation.json'

    def write(path, payload):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding='utf-8')

    fx.d._config.agents['claude'] = replace(fx.d._config.agents['claude'], env={'CCB_RESIDENCY': 'always'})
    coordinator, executor = _attach(fx.d)
    assert coordinator._workers == {} and coordinator.private_worker('claude') is False
    write(sidecar, dict(ccb_session_id='l1'))
    assert coordinator.can_claim('claude') is True
    write(sidecar, dict(ccb_session_id='l1', ccb_worker_mode='auto'))
    assert coordinator.can_claim('claude') is False  # the pane is still a non-interactive supervisor
    write(sidecar, dict(ccb_session_id='l2'))
    write(record, dict(binding=dict(launch='l1')))
    # Nothing proves launch l2 owns the history an earlier launch recorded.
    assert coordinator.can_claim('claude') is False
    sidecar.unlink()
    assert coordinator.can_claim('claude') is False  # a record whose launch cannot be read blocks
    record.unlink()
    assert coordinator.can_claim('claude') is True


@pytest.mark.parametrize('field,value', [
    ('phase', 'sleeping'), ('child', 777), ('born', None), ('checkpoint', 'x'), ('probe', None),
    ('probe', dict(session_id='native', revision='rev', idle='yes', reason='idle', pid=10,
                   runtime_instance_id='instance')),
    ('probe', dict(session_id='native', revision='rev', idle=True, reason='idle', pid=11,
                   runtime_instance_id='instance')),
])
def test_unknown_control_answer_never_passes(fx, field, value):
    answer = _status()
    answer[field] = value
    with pytest.raises(w.Blocked):
        m.status_of(fx.binding, answer)


def test_child_that_is_not_the_supervisors_own_is_refused(fx, monkeypatch):
    monkeypatch.setitem(PROCESSES, 10, (999, 555))
    with pytest.raises(w.Blocked, match='child_conflict'):
        m.status_of(fx.binding, _status())
    with pytest.raises(w.Blocked):
        m.native_key(_status(idle=False, reason='starting'))


# --- wake and claim -------------------------------------------------------------------------


def test_cold_supervisor_is_not_woken_without_demand(fx):
    fx.slot.observe(IDLE)
    assert fx.binding.ops() == ['status']
    assert fx.slot.summary['residency_state'] == 'cold' and not fx.slot.can_claim()
    assert fx.slot.due(fx.clock[0] + 10_000) is False


def test_demand_wakes_hibernated_with_the_exact_checkpoint_and_claims(fx):
    job, obs = _head(fx)
    fx.binding.status = _status('hibernated')
    fx.slot._save(fx.binding, 'hibernated', CP, 'old')
    fx.binding.script = [_status('hibernated'), _opening(CP)]  # the current status, then the wake still opening
    fx.slot.activate(obs)
    assert fx.binding.ops() == ['status', 'wake', 'status', 'status', 'publish', 'status']
    assert fx.binding.calls[1][1] == dict(checkpoint=CP) and fx.binding.calls[4][1] == dict(checkpoint=CP, pid=10)
    assert not fx.slot.path.exists() and fx.slot.summary['residency_state'] == 'resident'
    assert fx.slot.can_claim(job.job_id) and not fx.slot.can_claim('other-job')
    assert fx.slot.control()['child'] == 10 and fx.slot.control()['runtime_instance_id'] == 'instance'


def test_missing_daemon_record_adopts_the_supervisor_checkpoint(fx):
    job, obs = _head(fx)
    fx.binding.status = _status('hibernated')
    fx.slot.activate(obs)
    assert fx.binding.calls[1][1] == dict(checkpoint=CP) and fx.slot.can_claim(job.job_id)


def test_record_of_another_launch_is_never_bypassed_or_deleted(fx):
    # Regression: only the daemon adoption transaction may move a record to a new
    # owner; a replacement launch proves nothing, so the agent stays blocked.
    _, obs = _head(fx)
    fx.binding.status = _status('hibernated')
    fx.slot._save(NS(identity=dict(launch='earlier')), 'hibernated', dict(CP, revision='other'), 'old')
    with pytest.raises(w.Blocked, match='checkpoint_owner_changed'):
        fx.slot.activate(obs)
    fx.slot.observe(IDLE)
    assert [op for op in fx.binding.ops() if op != 'status'] == []
    assert fx.slot.summary['residency_reason'] == 'checkpoint_owner_changed'
    assert fx.slot.path.exists() and not fx.slot.can_claim()


def test_cold_wake_is_refused_when_a_native_session_was_bound(fx):
    _, obs = _head(fx)
    fx.binding.native_bound = True
    with pytest.raises(w.Blocked, match='history_without_checkpoint'):
        fx.slot.activate(obs)
    assert fx.binding.ops() == ['status']


def test_fresh_instance_claims_on_ingress_proof_but_never_sleeps(fx):
    job, obs = _head(fx)
    fx.binding.opened_probe = dict(idle=False, reason='thread_unpersisted', ingress_ready=True)
    fx.slot.activate(obs)
    publish = next(fields for op, fields in fx.binding.calls if op == 'publish')
    assert fx.binding.calls[1][1] == dict(checkpoint=None) and publish == dict(checkpoint=None, pid=10)
    assert fx.slot.can_claim(job.job_id) and not fx.slot.path.exists()
    fx.clock[0] += 7200
    fx.binding.status = _status('resident', None)
    fx.slot.observe(IDLE)
    fx.clock[0] += 1800
    fx.slot.observe(IDLE)
    assert 'sleep' not in fx.binding.ops() and fx.slot.summary['residency_reason'] == 'not_checkpointable'


def test_restored_session_that_is_not_idle_is_never_ready(fx):
    _, obs = _head(fx)
    fx.binding.status = _status('waking', CP, idle=False, reason='thread_unpersisted', ingress_ready=True)
    with pytest.raises(w.Blocked, match='thread_unpersisted'):
        fx.slot.activate(obs)
    assert 'publish' not in fx.binding.ops() and not fx.slot.can_claim()


def test_blocked_supervisor_never_claims(fx):
    _, obs = _head(fx)
    fx.binding.status = _status('blocked')
    with pytest.raises(w.Blocked, match='worker_blocked'):
        fx.slot.activate(obs)
    assert fx.binding.ops() == ['status']


def test_changed_config_fences_a_ready_slot(fx):
    job, obs = _head(fx)
    fx.slot.activate(obs)
    assert fx.slot.can_claim(job.job_id)
    fx.d._config.agents['claude'] = replace(fx.d._config.agents['claude'], env={'CCB_RESIDENCY': 'always'})
    assert not fx.slot.can_claim(job.job_id)


def test_control_follows_the_exact_job_through_the_claim(fx):
    job, obs = _head(fx)
    fx.slot.activate(obs)
    assert fx.slot.control()['child'] == 10 and fx.slot.control(job.job_id)['session_id'] == 'native'
    state = fx.d._state
    state.remove_queued_for(TargetKind.AGENT, 'claude', job.job_id)
    assert fx.slot.control() is None and not fx.slot.can_claim()  # neither queued nor active
    state.mark_active_for(TargetKind.AGENT, 'claude', job.job_id)
    sync_runtime(fx.d, 'claude', state=AgentState.BUSY)
    # A residency rerun that sees the busy agent clears only the expiring pre-claim grant.
    fx.slot.observe(NS(reason=ResidencyReason.ACTIVE_JOB, pending_count=0, summary_drift=False))
    assert fx.slot.ready is None
    assert fx.d._registry.get('claude').state is AgentState.BUSY
    control = fx.slot.control()
    assert control['child'] == 10 and control['runtime_instance_id'] == 'instance'
    assert fx.slot.control(job.job_id)['child'] == 10 and fx.slot.control('other-job') is None
    assert not fx.slot.can_claim(job.job_id)  # the pre-claim gate itself is not weakened
    fx.d._registry.upsert_authority(replace(fx.d._registry.get('claude'), binding_generation=2, runtime_generation=2))
    assert fx.slot.control() is None and fx.slot.control(job.job_id) is None


def test_implicit_auto_supervisor_launches_cold_and_stays_owned_driven_and_stoppable(fx):
    """What the project's implicit ``auto`` launches: an ``auto`` supervisor that opens a session for its first task alone."""
    fx.d._config.agents['claude'] = replace(fx.d._config.agents['claude'], env={'CCB_RESIDENCY': 'auto'},
                                            inherited_env_keys=('CCB_RESIDENCY',), implicit_residency=True)
    fx.slot.guard(fx.binding)  # owned as before: the same mode and signature as an explicit auto launch
    assert (fx.binding.mode, fx.binding.status['phase'], fx.binding.bound()) == ('auto', 'cold', False)
    # A stop before any task: no child to settle and no checkpoint to seal, so nothing is refused or sent.
    settled = wl.settle(fx.d, 'claude')
    assert (settled.kind, settled.phase, settled.checkpoint, settled.hibernated) == ('managed', 'cold', None, False)
    assert fx.binding.ops() == ['status'] and not fx.slot.path.exists()
    # The first queued task alone opens the session, and only that instance may be claimed for it.
    job = fx.d.submit(_ask(fx.ctx, 'claude')).jobs[0]
    coordinator, executor = _attach(fx.d, host_budget=StubBudget(), project_budget=StubBudget())
    coordinator.reconcile()
    executor.run_all()
    slot = coordinator._workers['claude']
    assert fx.binding.ops() == ['status', 'status', 'wake', 'status', 'publish', 'status']
    assert fx.binding.calls[2][1] == dict(checkpoint=None)
    assert fx.binding.calls[4][1] == dict(checkpoint=None, pid=10)
    assert slot.summary['residency_state'] == 'resident' and not slot.path.exists()
    assert coordinator.can_claim('claude', job.job_id) and not coordinator.can_claim('claude', 'other-job')
    assert coordinator.worker_control('claude', job.job_id)['child'] == 10
    # The session a task opened is not durable before that task is recorded: until then a stop waits.
    with pytest.raises(wl.WorkerBusy, match='not_durable'):
        wl.settle(fx.d, 'claude')

# --- coordinator budgets --------------------------------------------------------------------


def test_busy_resident_waits_without_spending_the_launch_budget(fx, monkeypatch):
    job = fx.d.submit(_ask(fx.ctx, 'claude')).jobs[0]
    coordinator, executor = _attach(fx.d, host_budget=StubBudget(), project_budget=StubBudget(),
                                    backoff=BackoffPolicy(max_failures=1))
    slot = coordinator._workers['claude']
    monkeypatch.setattr(slot, 'guard', lambda *args: None)
    fx.binding.status = _status(idle=False, reason='starting')
    coordinator.reconcile()
    executor.run_all()
    assert not slot.can_claim() and 'publish' not in fx.binding.ops()
    assert executor.delayed['claude'] > 0  # a wait, not one of the bounded launch failures
    fx.binding.status = _status()
    executor.release_backoff()
    executor.run_all()
    assert slot.ready and slot.ready[1] == job.job_id and coordinator.can_claim('claude', job.job_id)


def test_repeated_launch_failure_parks(fx, monkeypatch):
    fx.d.submit(_ask(fx.ctx, 'claude'))
    coordinator, executor = _attach(fx.d, host_budget=StubBudget(), project_budget=StubBudget(),
                                    backoff=BackoffPolicy(max_failures=1))
    slot = coordinator._workers['claude']
    monkeypatch.setattr(slot, 'guard', lambda *args: None)
    # Each wake opens nothing and returns the supervisor to cold.
    fx.binding.script = [_status('cold', None), _opening(None), _status('cold', None)] * 2
    coordinator.reconcile()
    executor.run_all()
    assert fx.binding.calls[1][0] == 'wake' and coordinator.observation_for('claude')['next_attempt_in_s'] == 1.0
    executor.release_backoff()
    executor.run_all()
    parked = coordinator.observation_for('claude')
    assert parked['reason'] == 'activation_failed' and parked['next_attempt_in_s'] is None
    assert executor.delayed == {} and [op for op in fx.binding.ops() if op == 'wake'] == ['wake', 'wake']


# --- sleep and settle -----------------------------------------------------------------------


def test_idle_resident_sleeps_on_the_sealed_checkpoint(fx, monkeypatch):
    monkeypatch.setattr(fx.slot, 'guard', lambda *args: None)
    monkeypatch.setattr(m, 'quiet', lambda *args: None)  # the idle window is M5's; this is the wire
    fx.binding.status = _status()
    fx.slot.observe(IDLE)
    fx.clock[0] += 1800
    fx.slot.observe(IDLE)
    assert fx.binding.ops() == ['status', 'status', 'sleep']  # sample, then the idle window has elapsed
    assert fx.binding.calls[2][1] == dict(before=_status()['probe'], born=555, checkpoint=CP)
    saved = json.loads(fx.slot.path.read_text(encoding='utf-8'))
    assert saved['phase'] == 'hibernated' and saved['checkpoint'] == CP and saved['previous'] == 'instance'
    assert fx.slot.summary['residency_state'] == 'hibernated' and not fx.slot.can_claim()


def test_sleep_refused_by_the_supervisor_keeps_the_record_for_the_next_pass(fx, monkeypatch):
    monkeypatch.setattr(fx.slot, 'guard', lambda *args: None)
    monkeypatch.setattr(m, 'quiet', lambda *args: None)
    fx.binding.fail['sleep'] = 'task_unacked'
    fx.binding.status = _status()
    fx.slot.observe(IDLE)
    fx.clock[0] += 1800
    fx.slot.observe(IDLE)
    assert json.loads(fx.slot.path.read_text(encoding='utf-8'))['phase'] == 'quiescing'
    fx.slot.next_probe = fx.clock[0]
    fx.slot.observe(IDLE)
    assert not fx.slot.path.exists()  # the same instance is the survivor of the refused exit


def test_demand_arriving_before_the_sleep_revokes_it(fx, monkeypatch):
    monkeypatch.setattr(fx.slot, 'guard', lambda *args: None)
    fx.binding.status = _status()
    checks = []

    def late(d, name, *args):
        checks.append(name)
        if len(checks) == 2:
            d._state.enqueue(name, 'new')
        w.require(not d._state.has_outstanding(name), 'late_arrival')

    monkeypatch.setattr(m, 'quiet', late)
    fx.slot.observe(IDLE)
    fx.clock[0] += 1800
    fx.slot.observe(IDLE)
    assert 'sleep' not in fx.binding.ops() and not fx.slot.path.exists()
    assert fx.slot.summary['residency_reason'] == 'late_arrival'


def test_cancelled_demand_settles_a_waking_instance_without_a_claim(fx, monkeypatch):
    monkeypatch.setattr(fx.slot, 'guard', lambda *args: None)
    # The only test here that runs the real dispatch-idle check needs an idle mailbox summary.
    monkeypatch.setattr(w.resolve_stores(fx.d).mailbox, 'load', lambda name: NS(
        queue_depth=0, pending_reply_count=0, active_inbound_event_id=None, head_inbound_event_id=None))
    fx.binding.status = _status('waking', CP, runtime_instance_id='restored')
    fx.slot._save(fx.binding, 'waking', CP, 'instance')
    fx.slot.observe(IDLE)
    assert fx.binding.ops() == ['status', 'publish'] and not fx.slot.path.exists()
    assert fx.slot.summary['residency_state'] == 'resident' and not fx.slot.can_claim()


# --- typing at the pane: a native terminal child -------------------------------------------


NATIVE = dict(interactive=True, activity=3, editor_busy=False)  # what a native Pi child's probe adds


def test_a_whole_native_terminal_probe_passes_with_its_generation(fx):
    fx.binding.provider = 'pi'
    assert m.status_of(fx.binding, _status(**NATIVE))['probe']['activity'] == 3


@pytest.mark.parametrize('probe', [
    dict(interactive=True), dict(interactive=True, activity=3), dict(interactive=False, activity=3, editor_busy=False),
    dict(interactive=True, activity='3', editor_busy=False), dict(interactive=True, activity=True, editor_busy=False),
    dict(interactive=True, activity=-1, editor_busy=False), dict(interactive=True, activity=3, editor_busy='no'),
])
def test_native_terminal_probe_that_is_not_whole_never_passes(fx, probe):
    fx.binding.provider = 'pi'
    with pytest.raises(w.Blocked, match='control_unknown'):
        m.status_of(fx.binding, _status(**probe))


def test_activity_generation_belongs_to_the_idle_identity(fx):
    key = m.native_key(_status(**NATIVE))
    assert key[-1] == 3 and m.native_key(_status(**dict(NATIVE, activity=4))) != key
    assert m.native_key(_status()) == key[:-1] + (None,)  # a mailbox child carries no generation
    # The lifecycle kill gate shares this key: only the idle window refuses a draft.
    assert m.native_key(_status(**dict(NATIVE, editor_busy=True))) == key


def test_a_turn_typed_at_the_pane_restarts_the_idle_window(fx, monkeypatch):
    fx.binding.provider = 'pi'
    monkeypatch.setattr(fx.slot, 'guard', lambda *args: None)
    monkeypatch.setattr(m, 'quiet', lambda *args, **kwargs: None)
    fx.binding.status = _status(**NATIVE)
    fx.slot.observe(IDLE)
    fx.clock[0] += 1700
    # The user's own prompt and Pi's answer: the dispatcher dispatched nothing, so its idle time did not move.
    fx.binding.status = _status(**dict(NATIVE, activity=5))
    fx.slot.observe(IDLE)
    fx.clock[0] += 100  # the first sample's deadline passes
    fx.slot.observe(IDLE)
    fx.clock[0] += 1699
    fx.slot.observe(IDLE)
    assert 'sleep' not in fx.binding.ops()
    fx.clock[0] += 1
    fx.slot.observe(IDLE)
    assert fx.binding.calls[-1] == ('sleep', dict(before=_status(**dict(NATIVE, activity=5))['probe'], born=555,
                                                  checkpoint=CP))


def test_an_unsent_draft_is_never_slept_over_and_restarts_the_window_once_gone(fx, monkeypatch):
    fx.binding.provider = 'pi'
    monkeypatch.setattr(fx.slot, 'guard', lambda *args: None)
    monkeypatch.setattr(m, 'quiet', lambda *args, **kwargs: None)
    fx.binding.status = _status(**NATIVE)
    fx.slot.observe(IDLE)
    fx.clock[0] += 1700
    fx.binding.status = _status(**dict(NATIVE, activity=7, editor_busy=True))  # the user is typing
    fx.slot.observe(IDLE)
    assert (fx.slot.summary['residency_state'], fx.slot.summary['residency_reason']) == ('resident', 'draft_pending')
    fx.binding.status = _status(**dict(NATIVE, activity=9))  # sent, or cleared
    fx.clock[0] += 100
    fx.slot.observe(IDLE)
    fx.clock[0] += 1799
    fx.slot.observe(IDLE)
    assert 'sleep' not in fx.binding.ops()
    fx.clock[0] += 1
    fx.slot.observe(IDLE)
    assert fx.binding.ops()[-1] == 'sleep'


def test_a_held_draft_holds_the_queued_head_and_claims_nothing(fx):
    fx.binding.provider = 'pi'
    job, obs = _head(fx)
    fx.binding.status = _status(**dict(NATIVE, editor_busy=True))
    with pytest.raises(w.NativeBusy, match='draft_pending'):
        fx.slot.activate(obs)
    assert fx.slot.ready is None and fx.slot.resident is None
    assert not fx.slot.can_claim(job.job_id) and fx.slot.control(job.job_id) is None
    assert 'publish' not in fx.binding.ops()
    fx.binding.status = _status(**dict(NATIVE, activity=5))
    fx.slot.activate(obs)
    assert fx.slot.can_claim(job.job_id)


def test_a_held_draft_waits_as_a_busy_resident_not_a_failed_launch(fx, monkeypatch):
    fx.binding.provider = 'pi'
    job = fx.d.submit(_ask(fx.ctx, 'claude')).jobs[0]
    coordinator, executor = _attach(fx.d, host_budget=StubBudget(), project_budget=StubBudget(),
                                    backoff=BackoffPolicy(max_failures=1))
    slot = coordinator._workers['claude']
    monkeypatch.setattr(slot, 'guard', lambda *args: None)
    fx.binding.status = _status(**dict(NATIVE, editor_busy=True))
    coordinator.reconcile()
    executor.run_all()
    executor.release_backoff()
    executor.run_all()  # the draft is still there: past the launch budget a failed launch would be parked
    assert not slot.can_claim() and executor.delayed['claude'] > 0
    calls = len(fx.binding.calls)
    assert coordinator.panel('status')['agents'][0] == dict(
        name='claude', provider='claude', mode='auto', state='blocked', reason='draft_pending')
    # The read answered from the cache: no control operation, nothing scheduled, nothing granted.
    assert len(fx.binding.calls) == calls and slot.ready is None and 'publish' not in fx.binding.ops()
    fx.binding.status = _status(**dict(NATIVE, activity=5))
    executor.release_backoff()
    executor.run_all()
    assert slot.ready and slot.ready[1] == job.job_id and coordinator.can_claim('claude', job.job_id)


def test_draft_forwarded_at_publish_does_not_fail_a_manual_wake(fx):
    fx.binding.provider = 'pi'
    fx.binding.script = [_status('hibernated'), _status('waking', **NATIVE),
                         _status(**dict(NATIVE, editor_busy=True))]
    fx.slot.activate(None)
    assert fx.slot.summary['residency_state'] == 'resident'
    assert fx.slot.ready is None and fx.slot.control() is None
    assert fx.binding.ops() == ['status', 'wake', 'status', 'publish', 'status']


def test_direct_only_pi_auto_sleeps_without_creating_a_mailbox(fx, monkeypatch):
    fx.binding.provider = 'pi'
    fx.binding.status = _status(**NATIVE)
    mailbox = fx.d._layout.agent_mailbox_path('claude')
    assert not mailbox.exists()
    fx.slot.observe(IDLE)
    # Advance quiet()'s UTC dispatcher cooldown as well as the monotonic native idle window.
    from datetime import datetime, timedelta

    class AfterIdle(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(fx.rt.dispatch_idle_since) + timedelta(seconds=fx.slot.idle_s)

    monkeypatch.setattr(w, 'datetime', AfterIdle)
    fx.clock[0] += fx.slot.idle_s
    fx.slot.observe(IDLE)
    assert fx.slot.summary['residency_state'] == 'hibernated'
    assert fx.binding.ops()[-1] == 'sleep' and not mailbox.exists()


def test_manual_sleep_still_skips_the_idle_window_and_a_draft_refuses_it(fx, monkeypatch):
    fx.binding.provider = 'pi'
    monkeypatch.setattr(fx.slot, 'guard', lambda *args: None)
    monkeypatch.setattr(m, 'quiet', lambda *args, **kwargs: None)
    fx.binding.status = _status(**dict(NATIVE, editor_busy=True))
    with pytest.raises(w.Blocked, match='draft_pending'):
        fx.slot.sleep()
    assert fx.slot.summary['residency_state'] == 'resident' and fx.slot.sample is None
    assert fx.binding.ops() == ['status'] and not fx.slot.path.exists()
    # A draft arriving after that status is refused by the supervisor instead.
    fx.binding.status = _status(**NATIVE)
    fx.binding.fail['sleep'] = 'draft_pending'
    with pytest.raises(transport.Refused, match='draft_pending'):
        fx.slot.sleep()
    assert fx.slot.summary['residency_state'] == 'quiescing'
    fx.binding.fail.clear()
    fx.binding.status = _status(**dict(NATIVE, editor_busy=True))
    fx.slot.observe(IDLE)
    assert fx.slot.summary == dict(residency_state='resident', residency_reason='draft_pending')
    fx.binding.status = _status(**NATIVE)
    fx.slot.sleep()  # no sample was ever taken and no window elapses: a manual sleep still skips both
    assert fx.binding.calls[-1][1] == dict(before=_status(**NATIVE)['probe'], born=555, checkpoint=CP)
    assert fx.slot.summary['residency_state'] == 'hibernated'


# --- a sleep the supervisor refused, and a child that left on its own ------------------------


@pytest.mark.parametrize('final', [CP, dict(CP, revision='rev-2', leaf_id='leaf-2')])
def test_unconfirmed_sleep_restores_the_departed_pi_session(fx, final):
    job, obs = _head(fx)
    fx.binding.provider = 'pi'
    fx.slot._save(fx.binding, 'quiescing', CP, 'old')
    # Either the exit succeeded, or it was refused and a local turn preceded the user's own exit.
    fx.binding.status = _status('hibernated', final)
    fx.slot.activate(obs)
    assert fx.binding.calls[1] == ('wake', dict(checkpoint=final))
    assert fx.binding.calls[3] == ('publish', dict(checkpoint=final, pid=10))
    assert fx.slot.can_claim(job.job_id) and not fx.slot.path.exists()


@pytest.mark.parametrize('change', [dict(session_id='other'), dict(session_path='/other')])
def test_unconfirmed_sleep_never_adopts_another_history(fx, change):
    _, obs = _head(fx)
    fx.binding.provider = 'pi'
    fx.slot._save(fx.binding, 'quiescing', CP, 'old')
    fx.binding.status = _status('hibernated', dict(CP, revision='rev-2', **change))
    with pytest.raises(w.Blocked, match='resume_mismatch'):
        fx.slot.activate(obs)
    assert fx.binding.ops() == ['status'] and not fx.slot.can_claim()
    assert json.loads(fx.slot.path.read_text(encoding='utf-8'))['checkpoint'] == CP


# --- callers --------------------------------------------------------------------------------


REAL_BINDING = m.Binding


def test_worker_record_binds_only_with_its_exact_provider_identity(fx, monkeypatch):
    # A worker launch record names its provider; a missing or foreign one is refused.
    d, layout, pid = fx.d, fx.d._layout, os.getpid()
    cwd = str(Path.cwd())  # /proc/<pid>/cwd of this process is what the binding verifies
    sidecar = layout.ccb_dir / session_filename_for_agent('claude', 'claude')
    record = dict(ccb_session_id='launch', agent_name='claude', provider='claude',
                  ccb_project_id=fx.rt.project_id,
                  runtime_dir=str(layout.agent_provider_runtime_dir('claude', 'claude')), pane_id='%1',
                  tmux_socket_path='/tmp/tmux', workspace_path=cwd, work_dir=cwd,
                  start_dir=str(layout.ccb_dir.parent), ccb_worker_socket='/run/claude/control',
                  ccb_worker_signature='sig-claude', ccb_worker_mode='auto')
    d._registry.upsert_authority(replace(
        fx.rt, provider='claude', managed_by='ccbd', desired_state='mounted', terminal_backend='tmux',
        binding_source='provider-session', pane_state='alive', pane_id='%1', tmux_socket_path='/tmp/tmux',
        runtime_ref='tmux:%1', active_pane_id='%1', binding_generation=1, runtime_generation=1,
        daemon_generation=1, session_file=str(sidecar), workspace_path=cwd))
    atomic_write_json(layout.ccbd_lease_path, dict(ccbd_pid=pid, mount_state='mounted',
                                                   project_id=fx.rt.project_id, generation=1))
    monkeypatch.setattr(m, 'Binding', REAL_BINDING)
    monkeypatch.setattr(m, '_pane_pid', lambda rt, launch: pid)
    monkeypatch.setattr(transport, 'process', lambda p: (1, 444))
    sidecar.write_text(json.dumps(record), encoding='utf-8')
    binding = REAL_BINDING(d, 'claude')
    assert binding.launch == 'launch' and binding.socket == '/run/claude/control'
    without_provider = {key: value for key, value in record.items() if key != 'provider'}
    for foreign in (dict(provider='codex'), dict(ccb_worker_signature='other'), dict(agent_name='other')):
        for wrong in (without_provider, dict(record, **foreign)):
            sidecar.write_text(json.dumps(wrong), encoding='utf-8')
            with pytest.raises(w.Blocked, match='session_conflict'):
                REAL_BINDING(d, 'claude')


def test_queue_start_skips_draft_inspection_only_for_a_private_worker():
    dispatcher, slot, state = _draft_harness()
    dispatcher._residency = NS(private_worker=lambda name: True)
    assert _inspect_draft(dispatcher, state['job'], slot) is not None and state['draft_calls'] == 0
    dispatcher._residency = NS(private_worker=lambda name: False)
    assert _inspect_draft(dispatcher, state['job'], slot) is not None and state['draft_calls'] == 1


def test_runtime_adoption_reads_records_of_every_worker_kind(fx):
    assert runtime_module._worker_residency('omp') is True
    assert runtime_module._worker_residency('claude') is True
    assert runtime_module._worker_residency('codex') is False
