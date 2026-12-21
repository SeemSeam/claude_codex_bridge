"""Startup readiness of a dedicated residency worker, read from its own control status.

The launch writes the worker's session sidecar before the new pane process has
bound its control socket, so a committed runtime authority says nothing about
the worker itself. This asks the worker's existing ``status`` request through
the daemon's own verified binding (registry entry, sidecar signature and mode,
lease generation, peer pid) and classifies the answer. It never wakes,
publishes or otherwise drives a worker, and it never waits on the dispatcher:
a mount holds the start maintenance lock, so the dispatcher tick that
reconciles residency cannot run until the mount returns. One bounded wait is
shared by every worker of a mount, and only the mounted daemon asks at all,
because a worker answers nobody else.

``ready``    an authenticated status answer in a phase a started worker has.
``failed``   terminal: the pane is gone or replaced, the worker is ``blocked``,
             a foreign process owns its control socket, or it denies this daemon.
``pending``  neither, before the deadline; residency reconciliation observes
             the worker again later.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace

from .worker_sidecar import WorkerPane, pane_is_worker

READY = 'ready'
PENDING = 'pending'
FAILED = 'failed'
# Phases of a supervisor or an OMP worker that started; every later change is the daemon's own decision.
_STARTED_PHASES = frozenset({'cold', 'waking', 'resident', 'hibernated', 'quiescing'})
CONTROL_WAIT_S = 5.0
CONTROL_POLL_S = 0.1


@dataclass(frozen=True)
class WorkerControl:
    agent_name: str
    outcome: str
    reason: str

    @property
    def action(self) -> str:
        return f'worker_control_{self.outcome}:{self.agent_name}:{self.reason}'


def verify_worker_startup(
    *,
    paths,
    config,
    registry,
    project_id: str,
    workers: tuple[WorkerPane, ...],
    agent_names: tuple[str, ...],
    tmux_backend_factory,
    inspect_fn,
    wait_s: float | None = None,
    poll_s: float | None = None,
    sleep_fn=time.sleep,
    monotonic=time.monotonic,
    pid_fn=None,
) -> tuple[WorkerControl, ...]:
    """Classify each started worker of this mount from its own control status."""
    started: list[WorkerPane] = []
    for name in dict.fromkeys(agent_names):
        worker = _started_worker(workers, registry, name)
        if worker is not None:
            started.append(worker)
    if not started or not _mounted_daemon(paths, (pid_fn or os.getpid)()):
        return ()
    dispatcher = SimpleNamespace(_layout=paths, _registry=registry, _config=config)
    latest = {worker.agent_name: WorkerControl(worker.agent_name, PENDING, 'control_unavailable') for worker in started}
    pending = set(latest)
    deadline = monotonic() + max(0.0, float(CONTROL_WAIT_S if wait_s is None else wait_s))
    while True:
        for worker in started:
            if worker.agent_name in pending:
                control = _probe(
                    worker,
                    dispatcher=dispatcher,
                    project_id=project_id,
                    tmux_backend_factory=tmux_backend_factory,
                    inspect_fn=inspect_fn,
                )
                latest[worker.agent_name] = control
                if control.outcome != PENDING:
                    pending.discard(worker.agent_name)
        if not pending or monotonic() >= deadline:
            return tuple(latest[worker.agent_name] for worker in started)
        sleep_fn(max(0.0, float(CONTROL_POLL_S if poll_s is None else poll_s)))


def readiness_point(
    worker_control: tuple[WorkerControl, ...],
    agents: tuple[str, ...],
) -> tuple[str, str, tuple[str, ...]]:
    """``(status, source, agents)`` of the requested-agents-ready readiness point.

    A worker that failed takes the point down and a still pending one leaves it
    not reached; both name the agents that are ready. Without a worker nothing
    changes: committed authority is the point.
    """
    failed = {item.agent_name for item in worker_control if item.outcome == FAILED}
    if failed:
        return 'failed_before_ready', 'ccbd_start_flow_worker_control_failed', tuple(
            agent for agent in agents if agent not in failed
        )
    pending = {item.agent_name for item in worker_control if item.outcome == PENDING}
    if pending:
        return 'not_reached_at_rpc_return', 'ccbd_start_flow_worker_control_pending', tuple(
            agent for agent in agents if agent not in pending
        )
    return 'reached', 'ccbd_start_flow_authority_committed', tuple(agents)


def _probe(worker: WorkerPane, *, dispatcher, project_id: str, tmux_backend_factory, inspect_fn) -> WorkerControl:
    try:
        record = inspect_fn(tmux_backend_factory(socket_path=worker.socket_path), worker.pane_id)
    except Exception as exc:
        return WorkerControl(worker.agent_name, PENDING, type(exc).__name__)  # tmux could not answer: nothing is proven
    if record is None or getattr(record, 'alive', False) is not True:
        return WorkerControl(worker.agent_name, FAILED, 'worker_exited')
    if not pane_is_worker(record, worker, project_id=project_id):
        return WorkerControl(worker.agent_name, FAILED, 'worker_pane_replaced')
    try:
        phase = _worker_phase(dispatcher, worker)
    except Exception as exc:
        return _classify(worker, exc)
    if phase == 'blocked':
        return WorkerControl(worker.agent_name, FAILED, 'worker_blocked')
    if phase in _STARTED_PHASES:
        return WorkerControl(worker.agent_name, READY, phase)
    return WorkerControl(worker.agent_name, PENDING, 'control_unknown')


def _worker_phase(dispatcher, worker: WorkerPane) -> str:
    """The worker's own status answer, validated exactly as the daemon validates it later."""
    if worker.omp:
        from ccbd.services.dispatcher_runtime.residency_runtime import workers

        return str(workers.Binding(dispatcher, worker.agent_name).call('status').get('phase') or '')
    from ccbd.services.dispatcher_runtime.residency_runtime import managed

    binding = managed.Binding(dispatcher, worker.agent_name)
    return str(managed.status_of(binding, binding.call('status'))['phase'])


def _classify(worker: WorkerPane, exc: Exception) -> WorkerControl:
    from ccbd.services.dispatcher_runtime.residency_runtime.workers import Blocked
    from provider_backends.residency import transport

    if isinstance(exc, transport.Refused):
        reason = str(exc.reason)
    elif isinstance(exc, Blocked):
        reason = str(exc)
    elif worker.omp and type(exc) is ConnectionError:
        reason = str(exc)  # An OMP worker answers a refusal with the error's class name.
    else:
        reason = type(exc).__name__
    if reason in ('denied', 'PermissionError'):
        return WorkerControl(worker.agent_name, FAILED, 'control_denied')
    if reason == 'owner_conflict':
        return WorkerControl(worker.agent_name, FAILED, 'wrong_peer')
    return WorkerControl(worker.agent_name, PENDING, reason[:64])


def _started_worker(workers: tuple[WorkerPane, ...], registry, agent_name: str) -> WorkerPane | None:
    """The sidecar of this agent for the provider its registry entry names."""
    provider = ''
    spec_for = getattr(registry, 'spec_for', None)
    if callable(spec_for):
        try:
            provider = str(getattr(spec_for(agent_name), 'provider', '') or '').strip().lower()
        except Exception:
            provider = ''
    for worker in workers:
        if worker.agent_name == agent_name and (not provider or worker.provider == provider):
            return worker
    return None


def _mounted_daemon(paths, pid) -> bool:
    """This process is the daemon the project lease names: the only peer a worker answers."""
    try:
        lease = json.loads(Path(paths.ccbd_lease_path).read_bytes())
    except (AttributeError, OSError, TypeError, ValueError):
        return False
    return isinstance(lease, dict) and lease.get('ccbd_pid') == pid and lease.get('mount_state') == 'mounted'


__all__ = ['CONTROL_POLL_S', 'CONTROL_WAIT_S', 'FAILED', 'PENDING', 'READY', 'WorkerControl', 'readiness_point',
           'verify_worker_startup']
