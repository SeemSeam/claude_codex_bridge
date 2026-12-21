"""Mixed-provider residency routes through the real CCBD dispatcher.

Every non-OMP mailbox worker shares one route: a job reaches its Provider only
through the claim gate of the residency coordinator and the task channel of the
supervisor that owns the native session. This file drives that route end to end
for Claude Code, Codex, OpenCode and Pi in one project. The dispatcher, the
mailbox and message stores, the execution service, the managed execution
adapter, the residency coordinator and the supervisor all run unchanged.

Only the launch is replaced. A real worker is a tmux pane that runs the
supervisor; here the pane process is the test process itself, which also holds
the project lease, and the Provider behind each supervisor is a scripted session
(``Driver``) with one real child process. A test decides when that session opens
and when a task finishes, so a wake can be held, cancelled or corrupted at an
exact point. Nothing else is doubled: every task below crosses the supervisor's
control socket, is checked against the kernel identity of its child and is
acknowledged only after its result is durable.

Linux only, like the workers themselves.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading

import pytest

from agents.models import AgentRuntime, AgentState
from ccbd.api_models import DeliveryScope, JobStatus, MessageEnvelope, TargetKind
from ccbd.services.dispatcher import JobDispatcher
from ccbd.services.dispatcher_runtime.reply_delivery import is_reply_delivery_job
from ccbd.services.dispatcher_runtime.residency_runtime import managed as m
from ccbd.services.dispatcher_runtime.residency_runtime import workers as w
from ccbd.services.dispatcher_runtime.residency_runtime.budget import (
    HOST_ACTIVATION_SLOTS_PER_USER,
    PROJECT_ACTIVATION_SLOTS,
    SlotBudget,
    SlotLease,
)
from ccbd.services.registry import AgentRegistry
from cli.ask_sender import resolve_ask_sender
from cli.context import CliContext
from completion.models import CompletionSourceKind
from mailbox_runtime.targets import USER_ACTOR
from message_bureau import CallbackEdgeState
from project.ids import compute_project_id
from project.resolver import ProjectContext
from provider_backends.residency import policy, supervisor, transport
from provider_execution.base import ProviderSubmission
from provider_execution.dispatch_handoff import ACCEPTED, handoff_state_for
from provider_execution.registry import ProviderExecutionRegistry
from provider_execution.service import ExecutionService
from provider_execution.state_store import ExecutionStateStore
from storage.atomic import atomic_write_json
from storage.paths import PathLayout
from test_ccbd_residency import ManualExecutor, _config, _wait_until

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='residency workers are Linux tmux panes only')

NOW = '2026-12-16T00:00:00Z'
ONDEMAND, AUTO = policy.ONDEMAND, policy.AUTO
# The revision of a native session without history, as every verified driver reports it.
EMPTY_REVISION = hashlib.sha256(b'').hexdigest()
TERMINAL = frozenset({JobStatus.COMPLETED, JobStatus.CANCELLED, JobStatus.FAILED, JobStatus.INCOMPLETE})

# The anchor each real CLI expects around one task, by provider.
ANCHORED = {
    'claude': 'CCB_REQ_ID: {job}\n\n{body}\n\n',
    'codex': 'CCB_REQ_ID: {job}\n\n{body}\n',
    'opencode': 'CCB_REQ_ID: {job}\n\n{body}\n',
    'pi': 'CCB_REQ_ID: {job}\n\n{body}\n',
}


# --- the launch boundary (test only) -------------------------------------------------------


class Driver:
    """A scripted native session behind the real supervisor, with one real child process.

    ``open`` restores exactly the checkpoint it is given and a task appends to the
    session history, which ``checkpoint`` seals: a session that slept resumes with
    every earlier task still in it.
    """

    def __init__(self, state: Path) -> None:
        state.mkdir(parents=True)
        self.history = state / 'history.json'
        self.launch = threading.Event()  # the launch boundary: held, a wake stays opening
        self.launch.set()
        self.turn = threading.Event()  # the turn boundary: held, a task stays running
        self.turn.set()
        self.opened = threading.Event()
        self.proc = self.session = None
        self.revision, self.running, self.cancelled = EMPTY_REVISION, False, False
        self.opens: list = []
        self.runs: list = []
        self.children: list = []  # (pid, kernel start time) of every native child this session had

    def hold_launch(self) -> None:
        self.launch.clear()

    def release_launch(self) -> None:
        self.launch.set()

    def hold_turn(self) -> None:
        self.turn.clear()

    def release_turn(self) -> None:
        self.turn.set()

    def open(self, checkpoint=None) -> None:
        self.opens.append(checkpoint)
        self.opened.set()
        self.launch.wait(60)
        if checkpoint is None:
            self.session = 'sess-' + secrets.token_hex(8)
        else:
            history = json.loads(self.history.read_text(encoding='utf-8'))
            assert (history['session_id'], history['revision']) == (checkpoint['session_id'], checkpoint['revision'])
            self.session, self.revision = history['session_id'], history['revision']
        self.proc = subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE,
                                     start_new_session=True)
        self.children.append((self.proc.pid, transport.process(self.proc.pid)[1]))

    def probe(self) -> dict:
        return dict(session_id=self.session, revision=self.revision, idle=not self.running,
                    reason='task_running' if self.running else 'idle', pid=self.proc.pid)

    def checkpoint(self) -> dict:
        if not self.history.exists():
            raise ValueError('history not durable')
        history = json.loads(self.history.read_text(encoding='utf-8'))
        return dict(session_id=history['session_id'], revision=history['revision'], session_path=str(self.history))

    def run(self, body: str, *, delivery_id: str, reply: bool) -> str:
        self.running = True
        try:
            self.turn.wait(60)
            if self.cancelled:
                raise RuntimeError('cancelled')
            self.revision = hashlib.sha256((self.revision + body).encode()).hexdigest()
            self.history.write_text(json.dumps(dict(session_id=self.session, revision=self.revision)), encoding='utf-8')
            self.runs.append((body, delivery_id, reply))
            return 'echo:' + body
        finally:
            self.running = False

    def cancel(self) -> None:
        self.cancelled = True
        self.turn.set()

    def close(self) -> None:
        if self.running:
            raise RuntimeError('task still running')
        if self.proc is not None:
            self.proc.stdin.close()
            self.proc.wait(5)
            self.proc = None

    def destroy(self) -> None:
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait(5)
            self.proc = None


class Pane:
    """The ordinary pane adapter of one provider. A worker's job must never reach it."""

    def __init__(self, provider: str) -> None:
        self.provider = provider
        self.calls: list = []

    def start(self, job, *, context, now) -> ProviderSubmission:
        self.calls.append(('start', job.job_id))
        return ProviderSubmission(job_id=job.job_id, agent_name=job.agent_name, provider=self.provider, accepted_at=now,
                                  ready_at=now, source_kind=CompletionSourceKind.SESSION_EVENT_LOG, reply='',
                                  runtime_state={'mode': 'active', 'prompt_sent': True})

    def poll(self, submission, *, now):
        return None

    def cancel(self, submission) -> None:
        self.calls.append(('cancel', submission.job_id))

    def resume(self, job, submission, *, context, persisted_state, now):
        return submission

    def export_runtime_state(self, submission) -> dict:
        return dict(submission.runtime_state)


def gone(pid: int, born: int) -> bool:
    """Whether a native child exited; its kernel start time tells a reused pid apart."""
    try:
        return transport.process(pid)[1] != born
    except ProcessLookupError:
        return True


class Worker:
    """One launched worker: the production supervisor behind its control socket."""

    def __init__(self, project, name: str, *, guard: str | None = None) -> None:
        provider, mode = next((actor[1], actor[2]) for actor in project.actors if actor[0] == name)
        root = project.socket_root / name
        root.mkdir(mode=0o700)
        self.name, self.driver = name, Driver(root / 'state')
        self.signature = policy.signature(project.dispatcher._registry.spec_for(name))
        self.opts = dict(provider=provider, actor=name, cwd=str(root), home=str(root), state_dir=str(root / 'state'),
                         argv=['residency-scripted'], socket=str(root / 'control.sock'), launch='launch-' + name,
                         mode=mode, project_id=project.ctx.project_id)
        project.pane_pids[(name, self.opts['launch'])] = os.getpid()
        if guard is not None:
            (root / 'state' / supervisor.GUARD_NAME).write_text(guard, encoding='utf-8')
        self.sup = supervisor.Supervisor(self.driver, self.opts, project.layout.ccbd_lease_path, self.signature)
        self.server = supervisor.listen(self.opts['socket'])
        self.sup.start()
        threading.Thread(target=self._serve, daemon=True).start()
        if mode == AUTO:
            _wait_until(lambda: not self.sup.opening)  # launched resident: its first task needs no wake

    def request(self, operation: str = 'status', **fields) -> dict:
        """One control request exactly as the daemon's ``Binding`` sends it."""
        return dict(operation=operation, signature=self.signature, actor=self.name, launch=self.opts['launch'],
                    cwd=self.opts['cwd'], project_id=self.opts['project_id'], **fields)

    def _serve(self) -> None:
        """A real worker leaves ``serve`` through SystemExit, which ends its process; here that ends the thread."""
        try:
            self.sup.serve(self.server)
        except SystemExit:
            pass

    def close(self) -> None:
        self.sup.shutdown()
        for pid, born in self.driver.children:  # this worker's own children only; other projects are not its business
            assert gone(pid, born), f'native child {pid} outlived {self.name}'
        self.server.close()
        self.sup.fatal = True  # the serve loop's stop signal; a real worker leaves it through a signal
        try:
            os.unlink(self.opts['socket'])
        except OSError:
            pass


RealBinding = m.Binding


class Launched(RealBinding):
    """What the launcher, the runtime attach and the registry leave for ``Binding``.

    There is no tmux pane here: the pane process is this test process, which also
    holds the lease, so the peer, child, pane and lease checks of the real ``call``
    and ``status_of`` run unchanged.
    """

    def __init__(self, dispatcher, name, project) -> None:
        worker = project.workers[name]
        layout, runtime = dispatcher._layout, dispatcher._registry.get(name)
        spec = dispatcher._registry.spec_for(name)
        lease = json.loads(layout.ccbd_lease_path.read_bytes())
        w.require(runtime.daemon_generation == lease['generation'], 'lease_conflict')
        self.d, self.name, self.layout, self.rt = dispatcher, name, layout, runtime
        self.session, self.state_dir = None, Path(worker.opts['state_dir'])
        self.digest, self.mode = policy.signature(spec), policy.mode(spec)
        self.launch, self.socket = worker.opts['launch'], worker.opts['socket']
        self.cwd = Path(worker.opts['cwd'])
        self.pid, self.born = os.getpid(), transport.process(os.getpid())[1]
        self.lease = lease
        self.identity = dict(
            project_id=runtime.project_id, actor=name, launch=self.launch, cwd=str(self.cwd),
            daemon=runtime.daemon_generation, signature=self.digest, owner=self.pid, born_at=self.born,
            pane=runtime.pane_id, binding=runtime.binding_generation, runtime=runtime.runtime_generation,
            socket=runtime.tmux_socket_path)


def _runtime(name: str, ctx: ProjectContext, layout: PathLayout, pid: int) -> AgentRuntime:
    """A mounted worker runtime, as the runtime service attaches one."""
    pane = '%' + name
    return AgentRuntime(
        agent_name=name, state=AgentState.IDLE, pid=pid, started_at=NOW, last_seen_at=NOW, runtime_ref='tmux:' + pane,
        session_ref=f'{name}-session', workspace_path=str(layout.workspace_path(name)), project_id=ctx.project_id,
        backend_type='tmux', queue_depth=0, socket_path=None, health='healthy', desired_state='mounted',
        terminal_backend='tmux', pane_id=pane, active_pane_id=pane, tmux_socket_path=f'/tmp/{name}.sock',
        pane_state='alive', daemon_generation=1, runtime_generation=1, binding_generation=1)


class Project:
    """One CCBD project: the real dispatcher with its stores, the execution service and its workers."""

    def __init__(self, root: Path, socket_root: Path, actors, *, host: SlotBudget | None = None) -> None:
        self.actors = [tuple(actor) for actor in actors]
        self.root = root
        root.mkdir()
        config_dir = root / '.ccb'
        config_dir.mkdir()
        config_dir.joinpath('ccb.config').write_text(
            'cmd; ' + ','.join(f'{name}:{provider}' for name, provider, _ in self.actors) + '\n', encoding='utf-8')
        self.ctx = ProjectContext(cwd=root, project_root=root, config_dir=config_dir,
                                  project_id=compute_project_id(root), source='test')
        self.layout = PathLayout(root)
        config = _config(*[actor[0] for actor in self.actors])
        for name, provider, mode in self.actors:
            config.agents[name] = replace(config.agents[name], provider=provider,
                                          env={} if mode is None else {'CCB_RESIDENCY': mode})
        registry = AgentRegistry(self.layout, config)
        for index, (name, _provider, _mode) in enumerate(self.actors):
            registry.upsert_authority(_runtime(name, self.ctx, self.layout, 101 + index))
        self.generation = 1
        self.lease = dict(generation=1, daemon_instance_id='daemon-1', ccbd_pid=os.getpid(), mount_state='mounted',
                          project_id=self.ctx.project_id)
        self.layout.ccbd_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.layout.ccbd_lease_path, self.lease)
        self.panes = {provider: Pane(provider) for provider in {actor[1] for actor in self.actors}}
        execution_root = root / 'execution'
        execution_root.mkdir()
        self.execution = ExecutionService(ProviderExecutionRegistry(list(self.panes.values())), clock=lambda: NOW,
                                          state_store=ExecutionStateStore(PathLayout(execution_root)))
        self.dispatcher = JobDispatcher(self.layout, config, registry, execution_service=self.execution,
                                        clock=lambda: NOW)
        # The coordinator the dispatcher bound to its execution route, driven only when a test pumps it.
        self.coordinator = self.dispatcher._residency
        self.coordinator._executor.close()
        self.executor = ManualExecutor(self.coordinator._run_agent)
        self.coordinator._executor = self.executor
        self.coordinator._summary_interval_s = 0.0
        # The production budgets, on private directories: never the user's own per-user host budget.
        self.host = host or SlotBudget(root / 'host-budget', slots=HOST_ACTIVATION_SLOTS_PER_USER)
        self.coordinator._host_budget = self.host
        self.coordinator._project_budget = SlotBudget(self.layout.ccbd_dir / 'residency',
                                                      slots=PROJECT_ACTIVATION_SLOTS)
        self.socket_root = socket_root
        socket_root.mkdir()
        self.workers: dict = {}
        self.pane_pids: dict = {}

    # -- launching ------------------------------------------------------------------------------

    def launch(self, *names: str, guard: str | None = None) -> 'Project':
        for name in names:
            self.workers[name] = Worker(self, name, guard=guard)
        for slot in self.coordinator._workers.values():
            # A worker with no demand hibernates as soon as the mailbox lets it; a busy one never does.
            slot.idle_s = slot.min_resident_s = slot.probe_interval = 0
            slot.not_before = 0
        return self

    def close(self) -> None:
        for worker in self.workers.values():
            worker.driver.release_launch()
            worker.driver.release_turn()
        _wait_until(lambda: not any(worker.sup.opening for worker in self.workers.values()))
        for worker in self.workers.values():
            worker.close()
        self.coordinator.close()

    # -- the caller's side ----------------------------------------------------------------------

    def worker(self, name: str) -> Worker:
        return self.workers[name]

    def slot(self, name: str):
        return self.coordinator._workers[name]

    def provider(self, name: str) -> str:
        return next(actor[1] for actor in self.actors if actor[0] == name)

    def observe(self, name: str) -> dict:
        return self.coordinator.observation_for(name)

    def view(self, name: str) -> dict:
        """What ``queue <agent> --detail`` reports to a caller."""
        return self.dispatcher.queue(name, detail=True)['agent']

    def record(self, name: str) -> dict:
        return json.loads(self.slot(name).path.read_text(encoding='utf-8'))

    def control(self, name: str, *, operation: str = 'status', generation: int | None = None,
                socket: str | None = None, **fields) -> dict:
        """One authenticated control exchange with a worker, as the daemon makes it."""
        worker = self.workers[name]
        request = worker.request(operation, generation=self.lease['generation'] if generation is None else generation,
                                 **fields)
        return transport.call(socket or worker.opts['socket'], request, 5)

    def envelope(self, to: str, sender: str, body: str, *, scope=DeliveryScope.SINGLE, **options) -> MessageEnvelope:
        return MessageEnvelope(project_id=self.ctx.project_id, to_agent=to, from_actor=sender, body=body,
                               task_id='task-' + body, reply_to=None, message_type='ask', delivery_scope=scope,
                               route_options=dict(options))

    def ask(self, to: str, sender: str, body: str, **options):
        """One ask, as the CLI submits it. The job is what the caller's receipt names."""
        return self.dispatcher.submit(self.envelope(to, sender, body, **options)).jobs[0]

    # -- driving the dispatcher -----------------------------------------------------------------

    def settle(self, rounds: int = 8) -> None:
        """Pump evaluations and dispatcher passes until one pass starts nothing and nothing is left queued.

        A running job is not pending work: it ends through ``completed``.
        """
        for _ in range(rounds):
            self.executor.run_all()
            started = self.dispatcher.tick()
            self.executor.run_all()
            pending = [self.dispatcher._state.queued_items_for(TargetKind.AGENT, name) for name, *_ in self.actors]
            if not started and not any(pending):
                return
        raise AssertionError('the project did not settle: ' + self.pending_view())

    def pending_view(self) -> str:
        """Why the project is not at rest: each agent's queued and active work, and its residency state."""
        parts = []
        for name, *_ in self.actors:
            queued = []
            for job_id in self.dispatcher._state.queued_items_for(TargetKind.AGENT, name):
                job = self.dispatcher.get(job_id)
                queued.append(f'{job_id}:{job.status.value if job else "missing"}')
            active = self.dispatcher._state.active_job(name)
            observation = self.observe(name)
            worker = self.slot(name).summary if name in self.workers else {}
            parts.append(f'{name}: queued={queued} active={active} residency={observation["reason"]}'
                         f'/{observation["detail"]} {worker}')
        return '; '.join(parts)

    def completed(self, *jobs) -> tuple:
        """The terminal record of each job, as completed.

        A worker publishes a finished turn only after the turn's checkpoint is recorded, so a task
        that is still being settled is polled again. One poll collects every finished job of the
        project, so a job an earlier call already collected is accepted where it stands.
        """
        for job in jobs:
            def collected():
                self.dispatcher.poll_completions()
                return self.dispatcher.get(job.job_id).status in TERMINAL
            self.wait_for(collected, f'{job.job_id} was not completed')
        self.executor.run_all()
        records = tuple(self.dispatcher.get(job.job_id) for job in jobs)
        for job, record in zip(jobs, records):
            assert record.status is JobStatus.COMPLETED, (
                f'{job.job_id} ended {record.status.value}: {self.workers_view()}')
        return records

    def wait_runs(self, name: str, count: int = 1) -> None:
        """Wait until ``count`` turns of the worker ended natively and none is still running."""
        driver, sup = self.workers[name].driver, self.workers[name].sup

        def ended():
            with sup.lock:
                settling = any(task.state == 'running' for task in sup.tasks.values())
            return len(driver.runs) >= count and not driver.running and not settling
        self.wait_for(ended, f'{name} did not finish {count} turn(s)')

    def wait_for(self, condition, what: str) -> None:
        """Wait for a condition; a timeout reports the state of every agent and worker."""
        try:
            _wait_until(condition)
        except AssertionError as error:
            raise AssertionError(f'{what}: {self.pending_view()} | {self.workers_view()}') from error

    def workers_view(self) -> str:
        """Every worker's supervisor phase, the tasks it holds and what its native session did."""
        parts = []
        for worker in self.workers.values():
            with worker.sup.lock:
                tasks = {task_id: task.state for task_id, task in worker.sup.tasks.items()}
                phase, opening = worker.sup.phase, worker.sup.opening
            driver = worker.driver
            parts.append(f'{worker.name}: phase={phase} opening={opening} tasks={tasks} running={driver.running} '
                         f'runs={len(driver.runs)} opens={len(driver.opens)}')
        return '; '.join(parts)

    def rest(self, name: str) -> dict:
        """Let an idle worker hibernate. Returns its sealed record once its native child is gone."""
        worker, slot = self.worker(name), self.slot(name)
        child = worker.driver.children[-1]
        for _ in range(6):
            self.settle()
            if slot.summary['residency_state'] == 'hibernated':
                break
        assert slot.summary['residency_state'] == 'hibernated', f'{slot.summary} {self.pending_view()}'
        assert gone(*child) and worker.sup.phase == 'hibernated' and worker.driver.proc is None
        record = self.record(name)
        assert record['phase'] == 'hibernated' and record['checkpoint'] == worker.driver.checkpoint()
        return record

    def activate(self, name: str) -> threading.Thread:
        """Run one agent's evaluation on its own thread, as the production executor does."""
        self.executor.due.remove(name)
        thread = threading.Thread(target=self.coordinator._run_agent, args=(name,), daemon=True)
        thread.start()
        return thread

    def hold(self) -> None:
        for worker in self.workers.values():
            worker.driver.hold_launch()

    def release(self) -> None:
        for worker in self.workers.values():
            worker.driver.release_launch()

    def replace_daemon(self) -> dict:
        """A replaced daemon: a new lease generation and new binding epochs, read by every agent."""
        before = {name: self.dispatcher._registry.get(name) for name, *_ in self.actors}
        self.generation += 1
        self.lease = dict(self.lease, generation=self.generation, daemon_instance_id=f'daemon-{self.generation}')
        atomic_write_json(self.layout.ccbd_lease_path, self.lease)
        for runtime in before.values():
            self.dispatcher._registry.upsert_authority(replace(
                runtime, daemon_generation=self.generation, binding_generation=runtime.binding_generation + 1,
                runtime_generation=runtime.runtime_generation + 1))
        return before

    def write_lease(self, generation: int) -> None:
        self.lease = dict(self.lease, generation=generation)
        atomic_write_json(self.layout.ccbd_lease_path, self.lease)


def anchored(project: Project, name: str, job, body: str) -> str:
    """The task exactly as the provider's CLI receives it through the worker."""
    return ANCHORED[project.provider(name)].format(job=job.job_id, body=body)


def events(project: Project, job) -> list:
    return [event.type for event in project.dispatcher._event_store.read_since(job.agent_name)[1]
            if event.job_id == job.job_id]


def warm(project: Project, name: str, body: str = 'warm-up'):
    """One task that leaves the worker with durable native history, so that it can hibernate."""
    job = project.ask(name, 'user', body)
    project.settle()
    project.wait_runs(name)
    assert project.dispatcher.get(job.job_id).status is JobStatus.RUNNING
    project.completed(job)
    assert project.dispatcher.watch(job.job_id)['reply'] == 'echo:' + anchored(project, name, job, body).rstrip()
    assert project.worker(name).driver.runs == [(anchored(project, name, job, body), job.job_id, False)]
    return job


@pytest.fixture
def make(tmp_path, monkeypatch):
    """A project factory. The worker route of every project it made resolves through its own launch."""
    made, launched = [], {}
    socket_root = Path(tempfile.mkdtemp(prefix='ccb-routes-', dir=tempfile.gettempdir()))
    monkeypatch.setattr(m, 'OPEN_POLL_S', 0.01)
    # Under these the Claude prompt adds a language hint, which would change every native body compared below.
    for name in ('CCB_REPLY_LANG', 'CCB_LANG'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(m, 'Binding', lambda dispatcher, name: Launched(
        dispatcher, name, launched[dispatcher._layout.project_id]))
    monkeypatch.setattr(m, '_pane_pid', lambda runtime, launch: launched[runtime.project_id].pane_pids[
        (runtime.agent_name, launch)])

    def build(actors, name='project', *, host=None) -> Project:
        project = Project(tmp_path / name, socket_root / name, actors, host=host)
        launched[project.ctx.project_id] = project
        made.append(project)
        return project

    yield build
    for project in reversed(made):
        project.close()
    shutil.rmtree(socket_root, ignore_errors=True)


# --- one route for every provider ------------------------------------------------------------


def test_each_provider_takes_work_only_from_its_own_resident_worker(make):
    p = make([('alpha', 'claude', ONDEMAND), ('beta', 'codex', ONDEMAND), ('gamma', 'opencode', ONDEMAND),
              ('delta', 'pi', ONDEMAND), ('epsilon', 'codex', ONDEMAND), ('zeta', 'opencode', AUTO),
              ('omega', 'gemini', None)], 'providers').launch('alpha', 'beta', 'gamma', 'delta', 'epsilon', 'zeta')
    asked = ('alpha', 'beta', 'gamma', 'delta', 'zeta')
    jobs = {name: p.ask(name, 'user', f'task for {name}') for name in asked}
    plain = p.ask('omega', 'user', 'task for omega')

    # Accepted is not running: while no worker may take a job, the caller sees it queued with its lineage intact.
    for name, job in jobs.items():
        assert job.status is JobStatus.ACCEPTED
        view = p.view(name)
        assert view['runtime_state'] == 'idle' and view['queue_depth'] == 1
        assert view['execution_phase'] == 'queued' and view['execution_phase_reason'] == 'queued_lineage_confirmed'
    assert [job.agent_name for job in p.dispatcher.tick()] == ['omega']  # only the ordinary pane takes work at once
    assert p.panes['gemini'].calls == [('start', plain.job_id)]
    assert p.dispatcher.get(plain.job_id).status is JobStatus.RUNNING
    assert p.view('omega')['residency']['mode'] == 'observe-only'

    # Each head wakes exactly its own worker; a resident worker is claimable, but only a dispatcher pass claims.
    p.executor.run_all()
    for name, job in jobs.items():
        assert p.observe(name)['reason'] == 'request_queued' and p.observe(name)['actionable'] is True
        assert p.view(name)['residency']['residency_state'] == 'resident'
        assert p.coordinator.can_claim(name, job.job_id)
        assert p.dispatcher.get(job.job_id).status is JobStatus.ACCEPTED
    assert p.worker('epsilon').driver.opens == [] and p.worker('epsilon').sup.phase == 'cold'

    started = p.dispatcher.tick()
    assert sorted(job.agent_name for job in started) == sorted(asked)
    for name, job in jobs.items():
        worker = p.worker(name)
        assert p.dispatcher.get(job.job_id).status is JobStatus.RUNNING
        view = p.view(name)
        assert view['runtime_state'] == 'busy' and view['execution_evidence']['job_status'] == 'running'
        assert view['execution_phase'] != 'queued'
        # Durable caller evidence: the worker holds the task under the identity the supervisor reported.
        status = p.control(name)
        state = p.execution._active[job.job_id].runtime_state
        assert handoff_state_for(state) == ACCEPTED and state['task_admission'] == 'running'
        assert state['worker']['supervisor'] == os.getpid()
        assert (state['session_id'], state['runtime_instance_id'], state['worker']['child'],
                state['worker']['born']) == (
            status['probe']['session_id'], status['probe']['runtime_instance_id'], status['child'], status['born'])
        p.wait_runs(name)
        assert worker.driver.runs == [(anchored(p, name, job, f'task for {name}'), job.job_id, False)]
    assert p.worker('zeta').driver.opens == [None]  # launched resident: its first task needed no wake

    p.completed(*jobs.values())
    for name, job in jobs.items():
        assert p.dispatcher.watch(job.job_id)['reply'] == 'echo:' + anchored(p, name, job, f'task for {name}').rstrip()
    assert all(pane.calls == [] for provider, pane in p.panes.items() if provider in ANCHORED)

    # With nothing owed, every worker hibernates and the queue API reports it resting.
    for name in asked:
        p.rest(name)
        assert p.view(name)['residency']['residency_state'] == 'hibernated'


def test_broadcast_wakes_every_sleeping_worker_on_its_own_checkpoint(make):
    p = make([('alpha', 'claude', ONDEMAND), ('beta', 'codex', ONDEMAND), ('gamma', 'opencode', ONDEMAND),
              ('delta', 'pi', ONDEMAND), ('omega', 'gemini', None)], 'broadcast').launch(
                  'alpha', 'beta', 'gamma', 'delta')
    sleeping = ('alpha', 'beta', 'gamma', 'delta')
    for name in sleeping:
        warm(p, name)
        p.rest(name)
    sealed = {name: p.record(name)['checkpoint'] for name in sleeping}

    receipt = p.dispatcher.submit(p.envelope('all', 'user', 'standup', scope=DeliveryScope.BROADCAST))
    jobs = {job.agent_name: job for job in receipt.jobs}
    assert list(jobs) == sorted(name for name, *_ in p.actors)
    assert all(job.status is JobStatus.ACCEPTED for job in jobs.values()) and receipt.submission_id
    assert [job.agent_name for job in p.dispatcher.tick()] == ['omega']  # only the pane takes its share at once

    # One broadcast is one head per sleeping worker: each wakes on the session it went to sleep with.
    p.executor.run_all()
    for name in sleeping:
        assert p.observe(name)['reason'] == 'request_queued'
        assert p.worker(name).driver.opens[-1] == sealed[name]
        assert p.coordinator.can_claim(name, jobs[name].job_id)
        assert p.dispatcher.get(jobs[name].job_id).status is JobStatus.ACCEPTED
    p.settle()
    for name in sleeping:
        assert p.dispatcher.get(jobs[name].job_id).status is JobStatus.RUNNING
        p.wait_runs(name)
        assert p.worker(name).driver.runs[-1] == (anchored(p, name, jobs[name], 'standup'), jobs[name].job_id, False)
    p.completed(*(jobs[name] for name in sleeping))
    assert p.panes['gemini'].calls == [('start', jobs['omega'].job_id)]
    assert all(pane.calls == [] for provider, pane in p.panes.items() if provider in ANCHORED)


def test_the_caller_of_a_nested_ask_is_the_agent_ccb_caller_actor_names(make, monkeypatch):
    p = make([('alpha', 'pi', ONDEMAND), ('beta', 'claude', ONDEMAND)], 'actor').launch('alpha', 'beta')
    context = CliContext(command=None, cwd=p.root, project=p.ctx, paths=p.layout)
    monkeypatch.setenv('CCB_CALLER_ACTOR', 'alpha')
    assert resolve_ask_sender(context, None) == 'alpha'
    monkeypatch.setenv('CCB_CALLER_ACTOR', 'elsewhere')  # not an agent of this project
    assert resolve_ask_sender(context, None) == USER_ACTOR
    monkeypatch.setenv('CCB_CALLER_ACTOR', 'alpha')

    job = p.ask('beta', resolve_ask_sender(context, None), 'review the plan')
    p.settle()
    p.wait_runs('beta')
    p.completed(job)
    # The result belongs to that agent: it is projected into the agent's mailbox, and that alone wakes the agent.
    inbox = p.dispatcher.inbox('alpha', detail=True)
    assert [item['event_type'] for item in inbox['items']] == ['task_reply']
    assert p.worker('alpha').driver.opens == [None]
    assert p.observe('alpha')['reason'] == 'reply_unmaterialized'


def test_replies_from_other_providers_are_projected_into_the_callers_mailbox_and_delivered_as_reply_tasks(make):
    p = make([('alpha', 'pi', ONDEMAND), ('beta', 'claude', ONDEMAND), ('gamma', 'codex', ONDEMAND)],
             'replies').launch('alpha', 'beta', 'gamma')
    first = p.ask('beta', 'alpha', 'review the plan')
    second = p.ask('gamma', 'alpha', 'audit the plan')
    p.settle()
    p.wait_runs('beta')
    p.wait_runs('gamma')
    assert p.worker('alpha').driver.opens == []  # asking is not demand for the caller
    p.completed(first, second)

    # Each result is projected into the caller's mailbox. Before any delivery job exists, the reply alone is demand.
    inbox = p.dispatcher.inbox('alpha', detail=True)
    assert [item['event_type'] for item in inbox['items']] == ['task_reply', 'task_reply']
    assert p.dispatcher.inbox('alpha')['agent']['pending_reply_count'] == 2
    assert p.worker('alpha').driver.opens == [None]
    observation = p.observe('alpha')
    assert observation['reason'] == 'reply_unmaterialized' and observation['actionable'] is True
    assert observation['head']['kind'] == 'task_reply' and observation['head']['materialized'] is False

    # Each reply is handed to the caller's own Provider as a reply task, in mailbox order, without a request anchor.
    deliveries = []
    for count in (1, 2):
        p.settle()
        p.wait_runs('alpha', count)
        active = p.dispatcher.get(p.dispatcher._state.active_job('alpha'))
        assert is_reply_delivery_job(active) and active.status is JobStatus.RUNNING
        assert p.execution.dispatch_handoff_evidence(active.job_id).state == ACCEPTED
        deliveries.append(p.completed(active)[0])
    assert len(deliveries) == 2  # one delivery per reply, one at a time, in mailbox order
    runs = p.worker('alpha').driver.runs
    assert [(delivery_id, reply) for _, delivery_id, reply in runs] == [(job.job_id, True) for job in deliveries]
    bodies = [body for body, _, _ in runs]
    assert bodies[0].startswith('CCB_REPLY from=beta ') and bodies[1].startswith('CCB_REPLY from=gamma ')
    assert first.job_id in bodies[0] and 'review the plan' in bodies[0]
    assert second.job_id in bodies[1] and 'audit the plan' in bodies[1]
    assert not any(body.startswith('CCB_REQ_ID') for body in bodies)
    assert all('reply_delivery_consumed' in events(p, job) for job in deliveries)
    assert p.dispatcher.inbox('alpha', detail=True)['item_count'] == 0
    assert all(pane.calls == [] for pane in p.panes.values())


def test_a_chain_continuation_runs_on_the_parent_session_that_slept_before_the_chain(make):
    p = make([('alpha', 'claude', ONDEMAND), ('beta', 'codex', ONDEMAND)], 'chain').launch('alpha', 'beta')
    alpha, beta = p.worker('alpha'), p.worker('beta')
    warm(p, 'alpha')
    warm(p, 'beta')
    parent_session = p.rest('alpha')['checkpoint']
    child_session = p.rest('beta')['checkpoint']

    # The original task wakes its agent on the session it slept on and keeps its turn open.
    alpha.driver.hold_turn()
    parent = p.ask('alpha', 'user', 'plan the release')
    p.settle()
    assert p.dispatcher.get(parent.job_id).status is JobStatus.RUNNING
    assert alpha.driver.opens[-1] == parent_session
    # From inside that turn the agent delegates with ask --chain. The chained ask alone wakes the other worker.
    child = p.ask('beta', 'alpha', 'review the plan', mode='chain')
    edge = p.dispatcher._message_bureau.callback_edge_for_child_job(child.job_id)
    assert edge.state is CallbackEdgeState.PENDING
    assert (edge.parent_job_id, edge.callback_target_agent, edge.original_caller) == (parent.job_id, 'alpha', 'user')
    p.settle()
    assert p.dispatcher.get(child.job_id).status is JobStatus.RUNNING and beta.driver.opens[-1] == child_session
    p.wait_runs('beta')
    p.completed(child)
    edge = p.dispatcher._message_bureau.callback_edge(edge.edge_id)
    continuation = p.dispatcher.get(edge.continuation_job_id)
    assert edge.state is CallbackEdgeState.CONTINUATION_SUBMITTED and edge.child_status == 'completed'
    assert continuation.agent_name == 'alpha' and continuation.status is JobStatus.QUEUED
    assert continuation.request.message_type == 'chain_continuation'
    assert continuation.request.route_options['chain_edge_id'] == edge.edge_id
    assert p.observe('alpha')['reason'] == 'continuation_queued' and p.observe('alpha')['busy'] is True

    # The parent's own turn ends as a delegation: nothing reaches the caller before the chain result exists.
    alpha.driver.release_turn()
    p.wait_runs('alpha', 2)
    delegated = p.completed(parent)[0]
    assert delegated.terminal_decision['delegated'] is True and delegated.terminal_decision['suppress_reply'] is True
    # The continuation is the parent's next head. It runs on the session the parent turn used, without another launch.
    p.settle()
    assert p.dispatcher.get(continuation.job_id).status is JobStatus.RUNNING
    assert len(alpha.driver.opens) == 2
    body, delivery_id, reply = alpha.driver.runs[-1]
    assert (delivery_id, reply) == (continuation.job_id, False)
    assert body.startswith(f'CCB_REQ_ID: {continuation.job_id}\n\nCCB result-chain continuation.')
    assert 'Child agent: beta' in body and 'plan the release' in body
    assert 'echo:' + anchored(p, 'beta', child, 'review the plan').rstrip() in body  # the child's result
    p.wait_runs('alpha', 3)
    p.completed(continuation)
    assert p.dispatcher._message_bureau.callback_edge(edge.edge_id).state is CallbackEdgeState.DONE
    final = p.dispatcher.watch(continuation.job_id)['reply']
    assert 'plan the release' in final and 'review the plan' in final
    # The whole chain stayed on the parent's one native session, which sleeps again on its newer history.
    assert p.rest('alpha')['checkpoint']['session_id'] == parent_session['session_id']
    p.rest('beta')
    assert all(pane.calls == [] for pane in p.panes.values())


# --- demand that disappears, or a worker that cannot be trusted --------------------------------


def test_work_cancelled_before_the_launch_never_opens_the_worker(make):
    p = make([('alpha', 'claude', ONDEMAND)], 'cancelled').launch('alpha')
    worker = p.worker('alpha')
    withdrawn = p.ask('alpha', 'user', 'withdrawn')
    assert p.dispatcher.cancel(withdrawn.job_id).status is JobStatus.CANCELLED
    p.settle()
    assert p.observe('alpha')['reason'] == 'idle' and p.observe('alpha')['demand'] is False
    assert worker.driver.opens == [] and worker.sup.phase == 'cold' and worker.sup.tasks == {}
    assert 'job_started' not in events(p, withdrawn) and events(p, withdrawn)[-1] == 'job_cancelled'

    # The same while the activation waits for the host budget: a cancelled head never reaches the launch.
    held = [p.host.try_acquire() for _ in range(HOST_ACTIVATION_SLOTS_PER_USER)]
    assert p.host.try_acquire() is None
    waiting = p.ask('alpha', 'user', 'withdrawn while waiting')
    p.executor.run_all()
    observation = p.observe('alpha')
    assert observation['reason'] == 'budget_wait' and observation['detail'] == 'host:busy'
    assert observation['attempts'] == 0 and observation['next_attempt_in_s'] == 1.0
    assert p.dispatcher.cancel(waiting.job_id).status is JobStatus.CANCELLED
    for lease in held:
        lease.release()
    p.executor.release_backoff()
    p.executor.run_all()
    assert p.observe('alpha')['reason'] == 'idle' and p.observe('alpha')['demand'] is False
    assert worker.driver.opens == [] and worker.sup.phase == 'cold'
    # What was not withdrawn is launched and served afterwards.
    kept = p.ask('alpha', 'user', 'kept')
    p.settle()
    assert p.dispatcher.get(kept.job_id).status is JobStatus.RUNNING and worker.driver.opens == [None]
    assert worker.driver.runs[-1][1] == kept.job_id and p.panes['claude'].calls == []


def test_work_cancelled_while_the_worker_wakes_is_never_claimed_or_dispatched(make):
    p = make([('alpha', 'claude', ONDEMAND)], 'waking').launch('alpha')
    worker = p.worker('alpha')
    worker.driver.hold_launch()
    job = p.ask('alpha', 'user', 'withdrawn while waking')
    assert p.executor.due == ['alpha']
    waking = p.activate('alpha')
    _wait_until(worker.driver.opened.is_set)
    assert worker.sup.opening is True and worker.sup.phase == 'waking'
    assert p.dispatcher.get(job.job_id).status is JobStatus.ACCEPTED
    assert not p.coordinator.can_claim('alpha', job.job_id)
    assert p.dispatcher.cancel(job.job_id).status is JobStatus.CANCELLED
    worker.driver.release_launch()
    waking.join(10)
    assert not waking.is_alive()

    # The wake ended after the cancel: the publish is refused (the cancel ended the runtime's idle interval), so
    # nothing was published for the cancelled head, claimed or dispatched.
    assert p.slot('alpha').summary == {'residency_state': 'wake_blocked', 'residency_reason': 'generation_changed'}
    assert worker.driver.runs == [] and worker.sup.tasks == {} and p.panes['claude'].calls == []
    assert p.dispatcher.get(job.job_id).status is JobStatus.CANCELLED
    assert 'job_started' not in events(p, job)
    assert p.dispatcher.tick() == () and p.coordinator.worker_control('alpha', job.job_id) is None
    assert p.executor.delayed == {'alpha': 1.0}  # the attempt is retried, not lost

    # The retry reads the mailbox again: with no demand left, the instance that opened anyway is settled, not claimed.
    p.executor.release_backoff()
    p.executor.run_all()
    assert p.observe('alpha')['reason'] == 'idle' and p.observe('alpha')['demand'] is False
    assert p.slot('alpha').summary == {'residency_state': 'resident', 'residency_reason': None}
    assert worker.sup.phase == 'resident' and not p.coordinator.can_claim('alpha')
    # The next ask is served by that instance: one launch, not two.
    kept = p.ask('alpha', 'user', 'kept')
    p.settle()
    assert p.dispatcher.get(kept.job_id).status is JobStatus.RUNNING
    assert worker.driver.opens == [None] and worker.driver.runs[-1][1] == kept.job_id


@pytest.mark.parametrize(('damage', 'detail', 'reason', 'launches'), [
    ('torn_record', 'JSONDecodeError', 'JSONDecodeError', 0),
    ('corrupt_guard', 'Blocked', 'worker_blocked', 0),
    ('foreign_checkpoint', 'Refused', 'Refused', 1),
])
def test_untrusted_worker_state_refuses_activation_without_a_native_request(make, damage, detail, reason, launches):
    p = make([('alpha', 'claude', ONDEMAND)], 'damaged')
    p.launch('alpha', guard='{not json' if damage == 'corrupt_guard' else None)
    worker = p.worker('alpha')
    if damage == 'foreign_checkpoint':
        warm(p, 'alpha')
        p.rest('alpha')
        record = p.record('alpha')
        record['checkpoint']['session_id'] = 'f' * 32
        p.slot('alpha').path.write_text(json.dumps(record), encoding='utf-8')
    elif damage == 'torn_record':
        p.slot('alpha').path.parent.mkdir(parents=True, exist_ok=True)
        p.slot('alpha').path.write_text('{"binding": ', encoding='utf-8')
    job = p.ask('alpha', 'user', 'must not run')

    p.executor.run_all()
    observation = p.observe('alpha')
    assert observation['reason'] == 'activation_failed' and observation['detail'] == detail
    assert observation['actionable'] is False and observation['next_attempt_in_s'] == 1.0
    assert p.slot('alpha').summary == {'residency_state': 'wake_blocked', 'residency_reason': reason}
    assert p.dispatcher.tick() == () and p.dispatcher.get(job.job_id).status is JobStatus.ACCEPTED
    assert len(worker.driver.opens) == launches and all(run[1] != job.job_id for run in worker.driver.runs)
    assert worker.sup.tasks == {} and p.panes['claude'].calls == []
    assert p.dispatcher.cancel(job.job_id).status is JobStatus.CANCELLED
    if damage == 'foreign_checkpoint':
        # The refusal is the supervisor's own: it wakes only on the checkpoint it holds.
        with pytest.raises(transport.Refused, match='checkpoint_mismatch'):
            p.control('alpha', operation='wake', checkpoint=record['checkpoint'])

    if damage == 'torn_record':
        # Nothing bypasses the record. Once it is replaced, the next head is served by one launch.
        p.slot('alpha').path.unlink()
        kept = p.ask('alpha', 'user', 'served after the repair')
        p.executor.release_backoff()
        p.settle()
        assert p.dispatcher.get(kept.job_id).status is JobStatus.RUNNING
        assert len(worker.driver.opens) == 1 and worker.driver.runs[-1][1] == kept.job_id


def test_a_record_of_an_older_daemon_generation_wakes_nobody_until_it_is_adopted(make):
    p = make([('alpha', 'claude', ONDEMAND)], 'generations').launch('alpha')
    worker = p.worker('alpha')
    warm(p, 'alpha')
    sealed = p.rest('alpha')['checkpoint']
    older = p.replace_daemon()['alpha']
    job = p.ask('alpha', 'user', 'after the restart')

    # The record still names the daemon that sealed it: no wake, no claim, and the job stays with the caller.
    p.executor.run_all()
    assert p.observe('alpha')['reason'] == 'activation_failed' and p.observe('alpha')['detail'] == 'Blocked'
    assert p.slot('alpha').summary['residency_reason'] == 'checkpoint_owner_changed'
    assert worker.driver.opens == [None] and worker.sup.phase == 'hibernated'
    assert p.dispatcher.tick() == () and p.dispatcher.get(job.job_id).status is JobStatus.ACCEPTED
    # The worker itself answers only under the lease's current generation.
    with pytest.raises(transport.Refused, match='denied'):
        p.control('alpha', generation=older.daemon_generation)
    assert p.control('alpha')['phase'] == 'hibernated'

    # Only the adoption transaction moves the record; the same demand then wakes the sealed session.
    w.adopt_checkpoint(p.layout, older, p.dispatcher._registry.get('alpha'))
    p.executor.release_backoff()
    p.executor.run_all()
    assert worker.driver.opens[-1] == sealed
    assert p.coordinator.can_claim('alpha', job.job_id)
    # A lease that moves again between activation and claim revokes the claim before anything is dispatched.
    p.write_lease(p.generation + 1)
    assert p.dispatcher.tick() == () and p.dispatcher.get(job.job_id).status is JobStatus.ACCEPTED
    assert not p.coordinator.can_claim('alpha', job.job_id)
    assert p.coordinator.worker_control('alpha', job.job_id) is None
    p.write_lease(p.generation)
    p.settle()
    assert p.dispatcher.get(job.job_id).status is JobStatus.RUNNING
    assert worker.driver.runs[-1][1] == job.job_id and p.panes['claude'].calls == []


# --- capacity --------------------------------------------------------------------------------


def test_activation_is_one_per_project_and_two_per_host_across_projects(make, tmp_path):
    host = SlotBudget(tmp_path / 'host-budget', slots=HOST_ACTIVATION_SLOTS_PER_USER)
    one = make([('a1', 'claude', ONDEMAND), ('a2', 'codex', ONDEMAND)], 'one', host=host).launch('a1', 'a2')
    two = make([('b1', 'pi', ONDEMAND)], 'two', host=host).launch('b1')
    three = make([('c1', 'opencode', ONDEMAND)], 'three', host=host).launch('c1')
    jobs = {(project, name): project.ask(name, 'user', 'work')
            for project, names in ((one, ('a1', 'a2')), (two, ('b1',)), (three, ('c1',))) for name in names}
    for project in (one, two, three):
        project.hold()  # every launch waits at the boundary, so each permit it holds stays held

    first = one.activate('a1')
    _wait_until(one.worker('a1').driver.opened.is_set)
    one.activate('a2').join(10)
    assert one.observe('a2')['reason'] == 'budget_wait' and one.observe('a2')['detail'] == 'project:busy'
    assert not one.worker('a2').driver.opened.is_set()
    assert one.dispatcher.tick() == ()
    second = two.activate('b1')
    _wait_until(two.worker('b1').driver.opened.is_set)
    three.activate('c1').join(10)
    assert three.observe('c1')['reason'] == 'budget_wait' and three.observe('c1')['detail'] == 'host:busy'
    assert three.observe('c1')['attempts'] == 0 and three.executor.delayed == {'c1': 1.0}
    assert not three.worker('c1').driver.opened.is_set()
    assert three.dispatcher.tick() == ()
    assert host.try_acquire() is None and host.state == 'busy'
    opened = [(project, name) for project, name in jobs if project.worker(name).driver.opened.is_set()]
    assert opened == [(one, 'a1'), (two, 'b1')]

    for project in (one, two, three):
        project.release()
    for thread in (first, second):
        thread.join(10)
        assert not thread.is_alive()
    for project, name in ((one, 'a2'), (three, 'c1')):
        project.executor.release_backoff()
        project.executor.run_all()
        assert project.coordinator.can_claim(name, jobs[project, name].job_id)
    budgets = [(host, HOST_ACTIVATION_SLOTS_PER_USER)]
    budgets += [(project.coordinator._project_budget, PROJECT_ACTIVATION_SLOTS) for project in (one, two, three)]
    for budget, slots in budgets:
        leases = [budget.try_acquire() for _ in range(slots)]
        assert all(isinstance(lease, SlotLease) for lease in leases)
        for lease in leases:
            lease.release()
    assert all(project.dispatcher.get(job.job_id).status is JobStatus.ACCEPTED for (project, name), job in jobs.items())
    for project in (one, two, three):
        project.settle()
    for (project, name), job in jobs.items():
        assert project.dispatcher.get(job.job_id).status is JobStatus.RUNNING
    for (project, name), job in jobs.items():
        project.wait_runs(name)
        project.completed(job)
        assert project.worker(name).driver.runs == [(anchored(project, name, job, 'work'), job.job_id, False)]


def test_one_actor_name_in_two_projects_names_two_workers(make):
    one = make([('alpha', 'claude', ONDEMAND), ('beta', 'pi', ONDEMAND)], 'one').launch('alpha', 'beta')
    two = make([('alpha', 'codex', ONDEMAND)], 'two').launch('alpha')
    job = one.ask('alpha', 'user', 'for the first project')
    one.settle()
    assert one.dispatcher.get(job.job_id).status is JobStatus.RUNNING
    assert one.worker('alpha').driver.runs == [
        (anchored(one, 'alpha', job, 'for the first project'), job.job_id, False)]
    assert one.worker('beta').driver.opens == []
    assert two.worker('alpha').driver.opens == [] and two.worker('alpha').sup.phase == 'cold'
    assert two.executor.submissions == [] and two.coordinator.worker_control('alpha', job.job_id) is None
    # A worker answers only the daemon of its own project: the other project's identity is refused.
    with pytest.raises(transport.Refused, match='denied'):
        one.control('alpha', socket=two.worker('alpha').opts['socket'])
