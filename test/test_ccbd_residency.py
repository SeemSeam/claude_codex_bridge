from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from agents.models import (
    AgentRuntime,
    AgentSpec,
    AgentState,
    PermissionMode,
    ProjectConfig,
    QueuePolicy,
    RestoreMode,
    RuntimeMode,
    WorkspaceMode,
)
from agents.models_runtime.config_runtime.residency import ResidencyConfig
from ccbd.api_models import DeliveryScope, MessageEnvelope
from ccbd.reload_drain import DrainBounds, DrainIntent, DrainQueue, DrainQueueStore, DrainRecord
from ccbd.services.dispatcher import JobDispatcher
from ccbd.services.dispatcher_runtime.reply_delivery import prepare_reply_deliveries
from ccbd.services.dispatcher_runtime.residency import (
    BackoffPolicy,
    ResidencyCoordinator,
    ResidencyExecutor,
    SlotBudget,
    SlotLease,
    host_budget_directory,
)
from ccbd.services.dispatcher_runtime.residency_runtime import budget as budget_module
from ccbd.services.lifecycle import CcbdLifecycle, CcbdLifecycleStore
from ccbd.services.registry import AgentRegistry
from completion.models import CompletionConfidence, CompletionDecision, CompletionStatus
from message_bureau import CallbackEdgeRecord, CallbackEdgeState
from project.ids import compute_project_id
from project.resolver import ProjectContext
from storage.paths import PathLayout

LIB_DIR = Path(__file__).resolve().parents[1] / 'lib'
_NOW = '2026-03-30T00:00:00Z'


class ManualExecutor:
    """Deterministic stand-in for ResidencyExecutor: nothing runs until the test says so."""

    def __init__(self, run, *, name: str = '') -> None:
        self._run = run
        self.due: list[str] = []
        self.delayed: dict[str, float] = {}
        self.submissions: list[tuple[str, float]] = []
        self.closed = False

    def submit(self, key: str, *, delay_s: float = 0.0, expedite: bool = False) -> bool:
        self.submissions.append((key, delay_s))
        if self.closed or key in self.due:
            return False
        if key in self.delayed:
            if not expedite:
                return False
            del self.delayed[key]
        if delay_s > 0 and not expedite:
            self.delayed[key] = delay_s
        else:
            self.due.append(key)
        return True

    def run_all(self) -> None:
        while self.due:
            self._run(self.due.pop(0))

    def release_backoff(self) -> None:
        due = list(self.delayed)
        self.delayed.clear()
        self.due.extend(due)

    def stats(self) -> dict:
        return {'in_flight': None, 'queued': len(self.due), 'delayed': len(self.delayed), 'closed': self.closed}

    def close(self) -> None:
        self.closed = True
        self.due.clear()
        self.delayed.clear()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Lease:
    def __init__(self, on_release=None) -> None:
        self.released = False
        self._on_release = on_release

    def release(self) -> None:
        self.released = True
        if self._on_release is not None:
            self._on_release()


class StubBudget:
    """Budget double that hands out permits only while ``available`` is true."""

    def __init__(self, *, available: bool = True, on_acquire=None) -> None:
        self.available = available
        self.state = 'ready'
        self.held: list[Lease] = []
        self._on_acquire = on_acquire

    def try_acquire(self):
        if self._on_acquire is not None:
            self._on_acquire()
        if not self.available:
            self.state = 'busy'
            return None
        lease = Lease(on_release=self._release)
        self.held.append(lease)
        self.state = 'acquired'
        return lease

    def _release(self) -> None:
        self.held = [lease for lease in self.held if not lease.released]


def _bootstrap(project_root: Path) -> ProjectContext:
    project_root.mkdir()
    config_dir = project_root / '.ccb'
    config_dir.mkdir()
    (config_dir / 'ccb.config').write_text('cmd; demo:fake\n', encoding='utf-8')
    return ProjectContext(
        cwd=project_root,
        project_root=project_root,
        config_dir=config_dir,
        project_id=compute_project_id(project_root),
        source='test',
    )


def _config(*agents: str, residency: ResidencyConfig | None = None) -> ProjectConfig:
    return ProjectConfig(
        version=2,
        default_agents=tuple(agents),
        agents={
            name: AgentSpec(
                name=name,
                provider=name,
                target='.',
                workspace_mode=WorkspaceMode.GIT_WORKTREE,
                workspace_root=None,
                runtime_mode=RuntimeMode.PANE_BACKED,
                restore_default=RestoreMode.AUTO,
                permission_default=PermissionMode.MANUAL,
                queue_policy=QueuePolicy.SERIAL_PER_AGENT,
            )
            for name in agents
        },
        residency=residency,
        cmd_enabled=True,
    )


def _runtime(agent_name: str, ctx: ProjectContext, layout: PathLayout) -> AgentRuntime:
    return AgentRuntime(
        agent_name=agent_name,
        state=AgentState.IDLE,
        pid=101,
        started_at=_NOW,
        last_seen_at=_NOW,
        runtime_ref=f'{agent_name}-runtime',
        session_ref=f'{agent_name}-session',
        workspace_path=str(layout.workspace_path(agent_name)),
        project_id=ctx.project_id,
        backend_type='tmux',
        queue_depth=0,
        socket_path=None,
        health='healthy',
    )


def _dispatcher(root: Path, *agents: str, residency: ResidencyConfig | None = None) -> tuple[JobDispatcher, ProjectContext]:
    ctx = _bootstrap(root)
    layout = PathLayout(root)
    config = _config(*agents, residency=residency)
    registry = AgentRegistry(layout, config)
    for name in agents:
        registry.upsert(_runtime(name, ctx, layout))
    return JobDispatcher(layout, config, registry, clock=lambda: _NOW), ctx


def _install(dispatcher: JobDispatcher, coordinator: ResidencyCoordinator) -> ResidencyCoordinator:
    dispatcher._residency.close()
    dispatcher._residency = coordinator
    return coordinator


def _attach(dispatcher: JobDispatcher, **kwargs) -> tuple[ResidencyCoordinator, ManualExecutor]:
    executor: dict[str, ManualExecutor] = {}

    def factory(run, *, name: str = '') -> ManualExecutor:
        executor['manual'] = ManualExecutor(run, name=name)
        return executor['manual']

    kwargs.setdefault('clock', dispatcher._clock)
    coordinator = _install(dispatcher, ResidencyCoordinator(dispatcher, executor_factory=factory, **kwargs))
    return coordinator, executor['manual']


def _ask(ctx: ProjectContext, agent: str, *, sender: str = 'user', task: str = 'task-1') -> MessageEnvelope:
    return MessageEnvelope(
        project_id=ctx.project_id,
        to_agent=agent,
        from_actor=sender,
        body='hello',
        task_id=task,
        reply_to=None,
        message_type='ask',
        delivery_scope=DeliveryScope.SINGLE,
    )


def _decision(reply: str = 'done') -> CompletionDecision:
    return CompletionDecision(
        terminal=True,
        status=CompletionStatus.COMPLETED,
        reason='task_complete',
        confidence=CompletionConfidence.EXACT,
        reply=reply,
        anchor_seen=True,
        reply_started=True,
        reply_stable=True,
        provider_turn_ref='turn-1',
        source_cursor=None,
        finished_at=_NOW,
        diagnostics={},
    )


def _wait_until(condition, *, timeout_s: float = 10.0) -> None:
    pause = threading.Event()
    waited = 0.0
    while not condition():
        if waited >= timeout_s:
            raise AssertionError('condition not reached in time')
        pause.wait(0.01)
        waited += 0.01


# --- executor -------------------------------------------------------------------------------


def test_executor_coalesces_hints_into_one_run_and_one_rerun() -> None:
    started = threading.Event()
    rerun_done = threading.Event()
    release = threading.Event()
    runs: list[str] = []

    def run(key: str) -> None:
        runs.append(key)
        if len(runs) == 1:
            started.set()
            assert release.wait(5)
        else:
            rerun_done.set()

    executor = ResidencyExecutor(run)
    assert executor.submit('a') is True
    assert started.wait(5)
    assert [executor.submit('a') for _ in range(5)] == [False] * 5
    release.set()
    assert rerun_done.wait(5)
    assert runs == ['a', 'a']
    _wait_until(lambda: not executor.stats()['worker_alive'])  # idle worker exits by itself
    executor.close()
    assert executor.submit('b') is False
    assert executor.stats() == {
        'in_flight': None,
        'queued': 0,
        'delayed': 0,
        'worker_alive': False,
        'closed': True,
        'last_error': None,
    }


def test_executor_drops_hints_for_covered_keys_and_close_drops_queued_work() -> None:
    started = threading.Event()
    release = threading.Event()
    runs: list[str] = []
    executor: ResidencyExecutor = None  # type: ignore[assignment]

    def run(key: str) -> None:
        runs.append(key)
        if key == 'a':
            started.set()
            assert release.wait(5)
            executor.close()  # closed from inside the attempt: no self-join

    executor = ResidencyExecutor(run)
    assert executor.submit('a') is True
    assert started.wait(5)
    assert executor.submit('b') is True  # queued behind the running key
    assert executor.submit('b') is False  # a hint for a queued key changes nothing
    assert executor.submit('c', delay_s=30.0) is True
    assert executor.submit('c') is False  # a fresh hint does not shorten a backoff
    assert executor.stats() == {
        'in_flight': 'a',
        'queued': 1,
        'delayed': 1,
        'worker_alive': True,
        'closed': False,
        'last_error': None,
    }
    release.set()
    _wait_until(lambda: not executor.stats()['worker_alive'])
    assert runs == ['a']
    assert executor.submit('b') is False


def test_explicit_wake_advances_a_delayed_key() -> None:
    completed = threading.Event()
    runs = []

    def run(key):
        runs.append(key)
        completed.set()

    executor = ResidencyExecutor(run)
    try:
        assert executor.submit('agent', delay_s=30)
        assert not executor.submit('agent')
        assert executor.submit('agent', expedite=True)
        assert completed.wait(2)
        assert runs == ['agent'] and executor.stats()['delayed'] == 0
    finally:
        executor.close()


def test_executor_keeps_the_worker_alive_after_a_failing_attempt() -> None:
    runs: list[str] = []

    def run(key: str) -> None:
        runs.append(key)
        if len(runs) == 1:
            raise ValueError('bug outside the attempt failure handling')

    executor = ResidencyExecutor(run)
    assert executor.submit('a') is True
    _wait_until(lambda: executor.stats()['last_error'] is not None)
    assert executor.stats()['last_error'] == 'ValueError: bug outside the attempt failure handling'
    assert executor.submit('a') is True
    _wait_until(lambda: runs == ['a', 'a'])
    executor.close()


# --- budget ---------------------------------------------------------------------------------


def test_slot_budget_bounds_holders_and_release_is_idempotent(tmp_path: Path) -> None:
    budget = SlotBudget(tmp_path / 'project' / 'residency', slots=1)
    permit = budget.try_acquire()
    assert isinstance(permit, SlotLease)
    assert budget.state == 'acquired'
    assert budget.try_acquire() is None
    assert budget.state == 'busy'
    permit.release()
    permit.release()
    again = budget.try_acquire()
    assert again is not None
    again.release()

    shared = SlotBudget(tmp_path / 'host', slots=2)
    first = shared.try_acquire()
    second = shared.try_acquire()
    assert isinstance(first, SlotLease) and isinstance(second, SlotLease)
    assert shared.try_acquire() is None and shared.state == 'busy'
    first.release()
    third = shared.try_acquire()
    assert isinstance(third, SlotLease)
    second.release()
    third.release()
    assert sorted(path.name for path in (tmp_path / 'host').iterdir()) == ['slot-0.lock', 'slot-1.lock']


@pytest.mark.skipif(os.name == 'nt', reason='ownership check is POSIX-only')
def test_slot_budget_refuses_a_directory_owned_by_someone_else(tmp_path: Path) -> None:
    directory = tmp_path / 'host'
    directory.mkdir(mode=0o700)
    budget = SlotBudget(directory, slots=1, uid=budget_module.current_uid() + 1)
    assert budget.try_acquire() is None
    assert budget.state == 'unavailable'
    assert list(directory.iterdir()) == []


def test_host_budget_directory_is_per_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('XDG_RUNTIME_DIR', '/run/user/1000')
    monkeypatch.setattr(budget_module, 'current_uid', lambda: 1000)
    assert host_budget_directory() == Path('/run/user/1000/ccb-runtime/residency-1000')


_CHILD_HOLDER = '''
import sys
from ccbd.services.dispatcher_runtime.residency_runtime.budget import SlotBudget
budget = SlotBudget(sys.argv[1], slots=2)
lease = budget.try_acquire()
sys.stdout.write('held\\n' if lease else 'none\\n')
sys.stdout.flush()
sys.stdin.readline()
if lease:
    lease.release()
'''


@pytest.mark.skipif(os.name == 'nt', reason='POSIX advisory locks and SIGKILL')
def test_budget_slot_is_held_across_processes_and_freed_when_the_holder_dies(tmp_path: Path) -> None:
    def spawn() -> subprocess.Popen:
        child = subprocess.Popen(
            [sys.executable, '-c', _CHILD_HOLDER, str(directory)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env={**os.environ, 'PYTHONPATH': str(LIB_DIR)},
        )
        assert child.stdout.readline() == 'held\n'
        return child

    directory = tmp_path / 'host'
    first = spawn()
    second = spawn()
    try:
        parent = SlotBudget(directory, slots=2)
        assert parent.try_acquire() is None  # one user, two slots, both held by other processes
        first.kill()
        first.wait(10)
        freed = parent.try_acquire()
        assert isinstance(freed, SlotLease)  # the kernel dropped the dead holder's lock
        assert parent.try_acquire() is None
        freed.release()
        second.stdin.write('\n')
        second.stdin.flush()
        assert second.wait(10) == 0
        leases = [parent.try_acquire() for _ in range(2)]
        assert all(isinstance(lease, SlotLease) for lease in leases)
        assert parent.try_acquire() is None
        for lease in leases:
            lease.release()
    finally:
        for child in (first, second):
            if child.poll() is None:
                child.kill()


# --- observation ----------------------------------------------------------------------------


def test_queue_detail_reports_cached_residency_without_scheduling(tmp_path: Path) -> None:
    dispatcher, ctx = _dispatcher(tmp_path / 'repo', 'codex', 'claude')
    coordinator, executor = _attach(dispatcher)

    assert dispatcher.queue('codex', detail=True)['agent']['residency'] == {
        'agent_name': 'codex',
        'mode': 'observe-only',
        'reason': 'pending',
        'demand': None,
        'actionable': False,
        'busy': False,
        'head': None,
        'pending_count': 0,
        'stale_heads': 0,
        'summary_drift': False,
        'attempts': 0,
        'generation': 0,
        'observed_at': None,
        'next_attempt_in_s': None,
        'detail': None,
    }
    assert 'residency' not in dispatcher.queue('codex')['agent']
    assert 'residency' not in dispatcher.queue('all')['agents'][0]
    assert executor.submissions == []

    receipt = dispatcher.submit(_ask(ctx, 'codex'))
    executor.run_all()
    residency = dispatcher.queue('codex', detail=True)['agent']['residency']
    assert residency['reason'] == 'request_queued'
    assert residency['demand'] is True and residency['actionable'] is True and residency['busy'] is False
    assert residency['head']['kind'] == 'task_request' and residency['head']['materialized'] is True
    assert residency['head']['job_id'] == receipt.jobs[0].job_id
    assert residency['head']['position'] == 1 and residency['pending_count'] == 1
    assert residency['summary_drift'] is False
    assert residency['observed_at'] == _NOW and residency['generation'] == 1

    scheduled = list(executor.submissions)
    dispatcher.queue('all', detail=True)['agents']
    dispatcher.queue('claude', detail=True)
    assert executor.submissions == scheduled  # reading never schedules
    assert dispatcher.queue('claude', detail=True)['agent']['residency']['reason'] == 'pending'
    assert not (dispatcher._layout.ccbd_dir / 'residency').exists()


def test_hint_burst_is_coalesced_into_one_evaluation(tmp_path: Path) -> None:
    dispatcher, ctx = _dispatcher(tmp_path / 'repo', 'codex')
    coordinator, executor = _attach(dispatcher)
    dispatcher.submit(_ask(ctx, 'codex'))
    assert executor.submit('codex') is False  # the admission hint already queued it
    coordinator.notify('codex')
    coordinator.notify('unknown-agent')
    coordinator.notify('')
    assert executor.due == ['codex']
    executor.run_all()
    assert coordinator.observation_for('codex')['reason'] == 'request_queued'


def test_lost_hint_is_recovered_by_summary_reconciliation(tmp_path: Path) -> None:
    clock = Clock()
    dispatcher, ctx = _dispatcher(tmp_path / 'repo', 'codex')
    # The admission happened before this coordinator existed, so its hint is gone.
    job_id = dispatcher.submit(_ask(ctx, 'codex')).jobs[0].job_id
    coordinator, executor = _attach(dispatcher, summary_interval_s=10.0, monotonic=clock)

    coordinator.reconcile()  # first pass rebuilds every agent from durable state
    assert executor.due == ['codex']
    executor.run_all()
    assert coordinator.observation_for('codex')['head']['job_id'] == job_id

    executor.submissions.clear()
    clock.now += 3.0
    coordinator.reconcile()
    assert executor.submissions == []  # inside the interval nothing is read again

    # Cancellation never hints; the summary and queue depth change is the only trace.
    dispatcher.cancel(job_id)
    clock.now += 7.0
    coordinator.reconcile()
    assert executor.due == ['codex']
    executor.run_all()
    observation = coordinator.observation_for('codex')
    assert observation['reason'] == 'idle' and observation['demand'] is False and observation['head'] is None


def test_bootstrap_reconstruction_sees_a_reply_that_has_no_job_yet(tmp_path: Path) -> None:
    dispatcher, ctx = _dispatcher(tmp_path / 'repo', 'codex', 'claude')
    dispatcher.submit(_ask(ctx, 'codex', sender='claude', task='child'))
    child_job = dispatcher.tick()[0]
    dispatcher.complete(child_job.job_id, _decision(reply='child result'))

    # Reply before job: the caller's mailbox holds the reply, the delivery job is
    # only materialized by reply preparation on a later tick.
    mailbox_path = dispatcher._layout.agent_mailbox_path('claude')
    summary = json.loads(mailbox_path.read_text(encoding='utf-8'))
    assert summary['queue_depth'] == 1
    # The derived summary lags the history: depth 0 while the reply is still owed.
    summary['queue_depth'] = 0
    summary['mailbox_state'] = 'idle'
    mailbox_path.write_text(json.dumps(summary), encoding='utf-8')
    assert dispatcher.queue('claude')['agent']['queue_depth'] == 0

    coordinator, executor = _attach(dispatcher)
    coordinator.reconcile()
    assert executor.due == ['codex', 'claude']
    executor.run_all()

    reply = coordinator.observation_for('claude')
    assert reply['reason'] == 'reply_unmaterialized'
    assert reply['demand'] is True and reply['actionable'] is True and reply['busy'] is False
    assert reply['head']['kind'] == 'task_reply' and reply['head']['materialized'] is False
    assert reply['head'].get('job_id') is None and reply['head']['reply_id']
    assert reply['summary_drift'] is True and reply['pending_count'] == 1
    assert coordinator.observation_for('codex')['reason'] == 'idle'

    created = prepare_reply_deliveries(dispatcher)
    assert len(created) == 1
    executor.run_all()
    materialized = coordinator.observation_for('claude')
    assert materialized['reason'] == 'reply_delivery_pending'
    assert materialized['head']['materialized'] is True
    assert materialized['head']['job_id'] == created[0].job_id


def test_bootstrap_reconstruction_sees_a_continuation_owed_at_queue_depth_zero(tmp_path: Path) -> None:
    dispatcher, ctx = _dispatcher(tmp_path / 'repo', 'codex', 'claude')
    dispatcher.submit(_ask(ctx, 'codex', task='child'))
    child_job = dispatcher.tick()[0]
    dispatcher.complete(child_job.job_id, _decision())
    # Crash window: the chain edge reached child_completed, the continuation job was never admitted.
    dispatcher._message_bureau._callback_edge_store.append(
        CallbackEdgeRecord(
            edge_id='cb-owed',
            parent_job_id='job-parent',
            parent_message_id='msg-parent',
            parent_agent='claude',
            child_job_id=child_job.job_id,
            child_message_id='msg-child',
            callback_target_agent='claude',
            original_caller='user',
            original_task_id='task-child',
            state=CallbackEdgeState.CHILD_COMPLETED,
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    assert dispatcher.queue('claude')['agent']['queue_depth'] == 0

    coordinator, executor = _attach(dispatcher)
    coordinator.reconcile()
    executor.run_all()

    observation = coordinator.observation_for('claude')
    assert observation['reason'] == 'continuation_due'
    assert observation['demand'] is True and observation['actionable'] is True
    assert observation['head'] == {
        'kind': 'continuation',
        'reason': 'continuation_due',
        'position': 1,
        'edge_id': 'cb-owed',
        'message_id': 'msg-parent',
    }


def test_cancelled_head_is_reported_and_then_returns_to_idle(tmp_path: Path) -> None:
    dispatcher, ctx = _dispatcher(tmp_path / 'repo', 'codex')
    receipt = dispatcher.submit(_ask(ctx, 'codex'))
    coordinator, executor = _attach(dispatcher)
    coordinator.reconcile()
    executor.run_all()
    assert coordinator.observation_for('codex')['head']['job_id'] == receipt.jobs[0].job_id

    dispatcher._append_job(replace(dispatcher.get(receipt.jobs[0].job_id), cancel_requested_at=_NOW))
    coordinator.notify('codex')
    executor.run_all()
    cancelling = coordinator.observation_for('codex')
    assert cancelling['reason'] == 'job_cancelled'
    assert cancelling['demand'] is True and cancelling['actionable'] is False

    dispatcher.cancel(receipt.jobs[0].job_id)
    coordinator.notify('codex')
    executor.run_all()
    idle = coordinator.observation_for('codex')
    assert idle['reason'] == 'idle' and idle['demand'] is False and idle['head'] is None
    assert idle['pending_count'] == 0


def test_running_job_is_observed_as_busy(tmp_path: Path) -> None:
    dispatcher, ctx = _dispatcher(tmp_path / 'repo', 'codex')
    dispatcher.submit(_ask(ctx, 'codex'))
    dispatcher.tick()
    coordinator, executor = _attach(dispatcher)
    coordinator.reconcile()
    executor.run_all()
    observation = coordinator.observation_for('codex')
    assert observation['reason'] == 'active_job' and observation['busy'] is True
    assert observation['demand'] is False


@pytest.mark.parametrize(
    ('blocker', 'reason'),
    [('disabled', 'agent_disabled'), ('draining', 'draining'), ('stopping', 'lifecycle_stopping'),
     ('manual_stop', 'agent_stopped')],
)
def test_suppressed_demand_reports_the_policy_that_blocks_it(tmp_path: Path, blocker: str, reason: str) -> None:
    dispatcher, ctx = _dispatcher(tmp_path / 'repo', 'codex')
    dispatcher.submit(_ask(ctx, 'codex'))
    layout = dispatcher._layout
    if blocker == 'disabled':
        dispatcher._config.agents['codex'] = replace(dispatcher._config.agents['codex'], dispatch_disabled=True)
    elif blocker == 'manual_stop':
        dispatcher._registry.upsert_authority(replace(dispatcher._registry.get('codex'), state=AgentState.STOPPED,
                                                       desired_state='stopped'))
    elif blocker == 'draining':
        bounds = DrainBounds()
        intent = DrainIntent(intent_id='drain-1', intent_kind='unload', agent_name='codex', created_at_s=0.0)
        record = DrainRecord.pending(intent, bounds=bounds, now_s=0.0)
        DrainQueueStore(layout).save(DrainQueue(bounds=bounds, records=(record,)))
    else:
        CcbdLifecycleStore(layout).save(
            CcbdLifecycle(
                project_id=ctx.project_id,
                desired_state='running',
                phase='stopping',
                generation=1,
                phase_started_at=_NOW,
            )
        )
    coordinator, executor = _attach(dispatcher)
    coordinator.reconcile()
    executor.run_all()

    observation = coordinator.observation_for('codex')
    assert observation['actionable'] is False
    assert observation['reason'] == reason
    if blocker == 'stopping':
        assert observation['demand'] is None and observation['head'] is None  # a stopping project reads no ledger
    else:
        assert observation['demand'] is True and observation['head']['kind'] == 'task_request'


# --- activation ----------------------------------------------------------------------------


def test_activation_never_runs_for_a_head_cancelled_while_waiting_for_budget(tmp_path: Path) -> None:
    dispatcher, ctx = _dispatcher(tmp_path / 'repo', 'codex')
    job_id = dispatcher.submit(_ask(ctx, 'codex')).jobs[0].job_id
    activated: list[str] = []

    def cancel_during_budget_wait() -> None:
        dispatcher.cancel(job_id)

    coordinator, executor = _attach(
        dispatcher,
        activator=lambda observation: activated.append(observation.head.job_id),
        project_budget=StubBudget(on_acquire=cancel_during_budget_wait),
        host_budget=StubBudget(),
    )
    coordinator.reconcile()
    executor.run_all()

    assert activated == []
    observation = coordinator.observation_for('codex')
    assert observation['mode'] == 'activating'
    assert observation['reason'] == 'idle' and observation['demand'] is False
    assert observation['attempts'] == 1


def test_activation_waits_for_the_host_budget_and_retries_with_backoff(tmp_path: Path) -> None:
    dispatcher, ctx = _dispatcher(tmp_path / 'repo', 'codex')
    job_id = dispatcher.submit(_ask(ctx, 'codex')).jobs[0].job_id
    activated: list[str] = []
    host = StubBudget(available=False)
    project = StubBudget()
    coordinator, executor = _attach(
        dispatcher,
        activator=lambda observation: activated.append(observation.head.job_id),
        project_budget=project,
        host_budget=host,
        backoff=BackoffPolicy(initial_s=1.0, max_s=4.0),
    )

    coordinator.reconcile()
    executor.run_all()
    waiting = coordinator.observation_for('codex')
    assert waiting['reason'] == 'budget_wait' and waiting['detail'] == 'host:busy'
    assert waiting['demand'] is True and waiting['head']['reason'] == 'request_queued'
    assert waiting['attempts'] == 0 and waiting['next_attempt_in_s'] == 1.0
    assert host.held == [] and project.held == []  # the project permit is not held while waiting
    assert executor.delayed == {'codex': 1.0}

    executor.release_backoff()
    executor.run_all()
    assert coordinator.observation_for('codex')['next_attempt_in_s'] == 2.0
    assert executor.delayed == {'codex': 2.0}
    executor.release_backoff()
    executor.run_all()
    assert coordinator.observation_for('codex')['next_attempt_in_s'] == 4.0  # capped
    assert activated == []

    host.available = True
    executor.release_backoff()
    executor.run_all()
    assert activated == [job_id]
    assert project.held == [] and host.held == []  # released after the attempt
    done = coordinator.observation_for('codex')
    assert done['reason'] == 'request_queued' and done['attempts'] == 1
    assert done['next_attempt_in_s'] is None and done['detail'] is None
    assert coordinator.stats()['deferred'] == 0


def test_failed_activation_backs_off_then_parks_until_the_next_hint(tmp_path: Path) -> None:
    dispatcher, ctx = _dispatcher(tmp_path / 'repo', 'codex')
    dispatcher.submit(_ask(ctx, 'codex'))
    calls: list[str] = []

    def activator(observation) -> None:
        calls.append(observation.agent_name)
        raise OSError('mount failed')

    coordinator, executor = _attach(
        dispatcher,
        activator=activator,
        host_budget=SlotBudget(tmp_path / 'host', slots=2),
        backoff=BackoffPolicy(initial_s=1.0, max_s=8.0, max_failures=3),
    )
    coordinator.reconcile()
    executor.run_all()
    failed = coordinator.observation_for('codex')
    assert failed['reason'] == 'activation_failed' and failed['detail'] == 'OSError'
    assert failed['attempts'] == 1 and failed['next_attempt_in_s'] == 1.0
    executor.release_backoff()
    executor.run_all()
    assert coordinator.observation_for('codex')['next_attempt_in_s'] == 2.0
    executor.release_backoff()
    executor.run_all()
    assert coordinator.observation_for('codex')['next_attempt_in_s'] == 4.0
    executor.release_backoff()
    executor.run_all()  # fourth consecutive failure: parked, no retry scheduled
    parked = coordinator.observation_for('codex')
    assert parked['reason'] == 'activation_failed' and parked['next_attempt_in_s'] is None
    assert parked['attempts'] == 4
    assert executor.delayed == {} and calls == ['codex'] * 4

    coordinator.notify('codex')  # a new hint gets exactly one fresh attempt
    executor.run_all()
    assert calls == ['codex'] * 5
    assert coordinator.observation_for('codex')['next_attempt_in_s'] is None


def test_scan_error_backs_off_and_leaves_the_last_demand_visible(tmp_path: Path) -> None:
    dispatcher, ctx = _dispatcher(tmp_path / 'repo', 'codex')
    dispatcher.submit(_ask(ctx, 'codex'))
    coordinator, executor = _attach(dispatcher)
    coordinator.reconcile()
    executor.run_all()
    assert coordinator.observation_for('codex')['reason'] == 'request_queued'

    dispatcher._layout.agent_inbox_path('codex').write_text('{"torn":', encoding='utf-8')
    coordinator.notify('codex')
    executor.run_all()
    failed = coordinator.observation_for('codex')
    assert failed['reason'] == 'scan_error' and failed['detail'] == 'JSONDecodeError'
    assert failed['demand'] is True and failed['head']['kind'] == 'task_request'
    assert failed['next_attempt_in_s'] == 1.0 and executor.delayed == {'codex': 1.0}


def test_close_mid_evaluation_drops_the_result(tmp_path: Path) -> None:
    armed: list[bool] = []
    holder: list[ResidencyCoordinator] = []

    def clock() -> str:
        if armed:
            holder[0].close()
        return _NOW

    ctx = _bootstrap(tmp_path / 'repo')
    layout = PathLayout(tmp_path / 'repo')
    config = _config('codex')
    registry = AgentRegistry(layout, config)
    registry.upsert(_runtime('codex', ctx, layout))
    dispatcher = JobDispatcher(layout, config, registry, clock=clock)
    dispatcher.submit(_ask(ctx, 'codex'))
    coordinator, executor = _attach(dispatcher)
    holder.append(coordinator)
    assert coordinator.stats()['generation'] == 1

    armed.append(True)
    coordinator.reconcile()
    executor.run_all()
    assert coordinator.observation_for('codex')['reason'] == 'pending'  # the late result is never published
    stats = coordinator.stats()
    assert stats['closed'] is True and stats['generation'] == 2
    armed.clear()
    submissions = list(executor.submissions)
    coordinator.notify('codex')
    coordinator.reconcile()
    assert executor.submissions == submissions and executor.due == []  # closed for good


# --- cross-project budgets ------------------------------------------------------------------


def test_one_project_serializes_activation_and_the_host_budget_admits_two_projects(tmp_path: Path) -> None:
    host = SlotBudget(tmp_path / 'host-budget', slots=2)
    gate = threading.Event()
    lock = threading.Lock()
    entered: list[str] = []
    inside = 0
    peak = 0

    def activator(observation) -> None:
        nonlocal inside, peak
        with lock:
            entered.append(observation.agent_name)
            inside += 1
            peak = max(peak, inside)
        gate.wait(10)
        with lock:
            inside -= 1

    # One project, two agents with demand: one worker, so one attempt at a time.
    project, ctx = _dispatcher(tmp_path / 'project', 'codex', 'claude')
    single = _install(project, ResidencyCoordinator(project, activator=activator, host_budget=host))
    project.submit(_ask(ctx, 'codex', task='a'))
    project.submit(_ask(ctx, 'claude', task='b'))
    _wait_until(lambda: len(entered) == 1)
    threading.Event().wait(0.2)
    assert len(entered) == 1 and single.stats()['in_flight'] in {'codex', 'claude'}

    # Two more projects of the same user: the host budget has two slots in total.
    others = []
    for name in ('second', 'third'):
        dispatcher, other_ctx = _dispatcher(tmp_path / name, 'codex')
        coordinator = _install(
            dispatcher,
            ResidencyCoordinator(
                dispatcher,
                activator=activator,
                host_budget=host,
                backoff=BackoffPolicy(initial_s=0.05, max_s=0.05),
            ),
        )
        dispatcher.submit(_ask(other_ctx, 'codex', task=name))
        others.append(coordinator)
    _wait_until(
        lambda: len(entered) == 2
        and sum(1 for item in others if item.observation_for('codex')['reason'] == 'budget_wait') == 1
    )
    blocked = [item for item in others if item.observation_for('codex')['reason'] == 'budget_wait']
    assert blocked[0].observation_for('codex')['detail'] == 'host:busy'
    assert host.try_acquire() is None

    gate.set()
    _wait_until(lambda: len(entered) == 4)
    for coordinator in (single, *others):
        coordinator.close()
    assert peak == 2  # one per project, two projects at once, never more
    assert sorted(entered) == ['claude', 'codex', 'codex', 'codex']
    released = host.try_acquire()
    assert isinstance(released, SlotLease)
    released.release()


def test_production_default_is_observe_only_and_touches_no_budget_file(tmp_path: Path) -> None:
    dispatcher, ctx = _dispatcher(tmp_path / 'repo', 'codex')
    coordinator = dispatcher._residency  # what JobDispatcher builds by itself
    assert coordinator.stats()['mode'] == 'observe-only'
    dispatcher.submit(_ask(ctx, 'codex'))
    coordinator.reconcile()
    _wait_until(lambda: coordinator.observation_for('codex')['reason'] == 'request_queued')
    coordinator.close()
    assert not (dispatcher._layout.ccbd_dir / 'residency').exists()
    assert coordinator.observation_for('codex')['reason'] == 'request_queued'


# --- due worker probes between two full heartbeats ---------------------------------------------------


class _Forbidden(BaseException):
    """Raised out of the heartbeat path by a read it must never make; no ``except Exception`` hides it."""


def _omp_worker_dispatcher(root: Path) -> tuple[JobDispatcher, ProjectContext]:
    """A dispatcher whose one agent is handed to a dedicated pane worker."""
    dispatcher, ctx = _dispatcher(root, 'omp')
    dispatcher._config.agents['omp'] = replace(dispatcher._config.agents['omp'], env={'CCB_OMP_WORKER': '1'})
    return dispatcher, ctx


def test_heartbeat_schedules_a_due_worker_from_memory_alone_and_never_waits(tmp_path: Path, monkeypatch) -> None:
    from ccbd.services.dispatcher_runtime.residency_runtime import coordinator as module

    dispatcher, _ = _omp_worker_dispatcher(tmp_path / 'repo')
    clock = Clock()
    coordinator, executor = _attach(dispatcher, monotonic=clock, host_budget=StubBudget(), project_budget=StubBudget())
    worker = coordinator._workers['omp']

    def forbidden(*args, **kwargs):
        raise _Forbidden('a due probe read a ledger or evaluated demand on the heartbeat')

    with monkeypatch.context() as patch:
        # The heartbeat path may read only the coordinator's memory: guard the two
        # ledger and demand entry points it actually imports.
        for name in ('hint_fingerprint', 'evaluate'):
            patch.setattr(module, name, forbidden)
        coordinator.schedule_due_workers()  # a worker is due as soon as it exists
        assert executor.due == ['omp']
        coordinator.schedule_due_workers()  # the run already queued covers it
        assert executor.due == ['omp'] and executor.submissions == [('omp', 0.0), ('omp', 0.0)]
        worker.next_probe, executor.due[:] = clock.now + 1, []
        coordinator.schedule_due_workers()
        assert executor.due == []
        coordinator._last_pass_at = clock.now
        clock.now += 1
        coordinator.reconcile()  # full heartbeat before the next mailbox summary pass
        assert executor.due == ['omp']
    coordinator.close()


@pytest.mark.parametrize('held', ['parked', 'manual', 'closed', 'busy'])
def test_due_scheduling_leaves_the_timing_of_what_already_owns_the_run_alone(tmp_path: Path, held: str) -> None:
    dispatcher, _ = _omp_worker_dispatcher(tmp_path / 'repo')
    clock = Clock()
    coordinator, executor = _attach(dispatcher, monotonic=clock, host_budget=StubBudget(), project_budget=StubBudget())
    slot, worker = coordinator._slots['omp'], coordinator._workers['omp']
    if held == 'parked':  # a failed activation: its backoff retry is the only run owed
        slot.failures, executor.delayed['omp'] = 3, 4.0
    elif held == 'manual':  # queued by the panel, which submitted the run itself
        slot.manual, slot.manual_since, executor.due[:] = 'wake', clock.now, ['omp']
    elif held == 'closed':
        coordinator.close()
    else:  # a reconciliation pass holds the coordinator
        assert coordinator._lock.acquire(blocking=False)
    before = (slot.failures, slot.manual, dict(executor.delayed), list(executor.due))
    coordinator.schedule_due_workers()
    assert (slot.failures, slot.manual, dict(executor.delayed), list(executor.due)) == before
    if held == 'busy':
        coordinator._lock.release()
        coordinator.schedule_due_workers()
        assert executor.due == ['omp']
    coordinator.close()


def test_idle_heartbeat_still_schedules_the_due_probes_of_a_resident_worker(tmp_path, monkeypatch) -> None:
    """The real heartbeat of an idle daemon: a full heartbeat every 30 seconds only, and the worker's
    own probes at its configured interval in between."""
    from types import SimpleNamespace

    from ccbd.app import CcbdApp
    from ccbd.app_runtime import lifecycle
    from test_v2_ccbd_socket import _prepare_project

    root = tmp_path / 'project'
    _prepare_project(root, 'version = 2\nentry_window = "main"\n\n[windows]\nmain = "omp:omp"\n\n'
                           '[residency]\nidle_s = 5\nprobe_interval_s = 1\n\n'
                           '[agents.omp]\nenv = { CCB_RESIDENCY = "ondemand" }\n')
    app = CcbdApp(root)
    app.lease = SimpleNamespace(generation=1)
    monkeypatch.setattr(app.mount_manager, 'refresh_heartbeat', lambda **kwargs: app.lease)
    time, full = [100.0], []
    monkeypatch.setattr(lifecycle, 'monotonic', lambda: time[0])
    monkeypatch.setattr(lifecycle, '_heartbeat_failures', lambda app: full.append(time[0]) or ())
    for name in ('CCB_CCBD_IDLE_FULL_HEARTBEAT_INTERVAL_S', 'CCB_CCBD_IDLE_TRIM_SECONDS',
                 'CCB_OMP_EXECUTION_MODE'):
        monkeypatch.delenv(name, raising=False)
    coordinator, executor = _attach(app.dispatcher, monotonic=lambda: time[0], host_budget=StubBudget(),
                                    project_budget=StubBudget())
    worker = coordinator._workers['omp']
    assert (worker.idle_s, worker.probe_interval) == (5, 1)  # the project's timing
    probed, observe = [], worker.observe
    monkeypatch.setattr(worker, 'observe', lambda obs: (probed.append(time[0]), observe(obs))[1])
    try:
        for second in range(100, 131):
            time[0] = float(second)
            app.heartbeat()
            executor.run_all()
    finally:
        coordinator.close()
    assert full == [100.0, 130.0]  # no full heartbeat every second
    assert probed == [float(second) for second in range(101, 130)]
