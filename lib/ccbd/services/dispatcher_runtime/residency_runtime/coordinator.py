from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from time import monotonic
from typing import Any, Callable

from agents.models import normalize_agent_name
from ccbd.system import utc_now

from .budget import (
    HOST_ACTIVATION_SLOTS_PER_USER,
    PROJECT_ACTIVATION_SLOTS,
    SlotBudget,
    host_budget_directory,
)
from .evaluate import evaluate, hint_fingerprint, lifecycle_stop_state
from .executor import ResidencyExecutor
from .models import ACTIVATING_MODE, OBSERVE_ONLY_MODE, ResidencyObservation, ResidencyReason
from .panel import MANUAL_ACTIONS, agent_payload, blocked_reason, mode_of, presented

DEFAULT_SUMMARY_INTERVAL_S = 10.0


@dataclass(frozen=True)
class BackoffPolicy:
    """Delay before the retry after each consecutive deferral, and when to stop retrying."""

    initial_s: float = 1.0
    max_s: float = 60.0
    multiplier: float = 2.0
    max_failures: int = 5

    def delay(self, failures: int) -> float:
        return min(self.initial_s * self.multiplier ** max(failures - 1, 0), self.max_s)


@dataclass
class _AgentSlot:
    failures: int = 0
    attempts: int = 0
    hint_fingerprint: tuple | None = None
    observation: ResidencyObservation | None = None
    # The manual sleep or wake the agent's next run owes, and how the last one ended.
    manual: str | None = None
    manual_running: bool = False
    last_action: str | None = None
    last_result: str | None = None
    last_reason: str | None = None
    # The opening a refused wake gave up on; its publication or replacement withdraws the refusal.
    last_attempt: int | None = None
    manual_since: float | None = None
    manual_waits: int = 0
    # The wake a foreground open of the project asked for: it waits for a busy budget, and
    # the worker it runs may only restore history the launch already holds.
    manual_foreground: bool = False


def _slot_key(agent_name: object) -> str:
    return normalize_agent_name(str(agent_name or '').strip())


class ResidencyCoordinator:
    """Demand coordinator for one project dispatcher.

    Admissions raise transient hints through :meth:`notify`; reconciliation
    compares cheap mailbox summaries to recover a hint that never arrived or was
    lost; each scheduled evaluation reads the agent's real pending head and
    records a :class:`ResidencyObservation`. Only a worker the agent's residency
    policy selects (the dedicated OMP pane or a non-OMP supervisor) or an
    injected activator can act, under the project and host budgets.

    ``generation`` is the fence: every evaluation carries the generation it
    started under, and :meth:`close` moves past it, so a result that lands after
    the coordinator closed is dropped instead of published or acted on.
    """

    def __init__(
        self,
        dispatcher,
        *,
        activator: Callable[[ResidencyObservation], None] | None = None,
        project_budget: SlotBudget | None = None,
        host_budget: SlotBudget | None = None,
        executor_factory: Callable[..., Any] = ResidencyExecutor,
        summary_interval_s: float = DEFAULT_SUMMARY_INTERVAL_S,
        backoff: BackoffPolicy | None = None,
        monotonic: Callable[[], float] = monotonic,
        clock: Callable[[], str] = utc_now,
    ) -> None:
        self._dispatcher = dispatcher
        self._activator = activator
        self._mode = ACTIVATING_MODE if activator is not None else OBSERVE_ONLY_MODE
        self._project_budget = project_budget
        self._host_budget = host_budget
        self._backoff = backoff or BackoffPolicy()
        self._summary_interval_s = float(summary_interval_s)
        self._monotonic = monotonic
        self._clock = clock
        self._lock = threading.Lock()
        self._closed = False
        self._generation = 1
        self._last_pass_at = float('-inf')
        agents = getattr(getattr(dispatcher, '_config', None), 'agents', None) or {}
        self._slots: dict[str, _AgentSlot] = {_slot_key(name): _AgentSlot() for name in agents}
        self._workers = {}
        self._dedicated = activator is None
        if activator is None:
            self._sync_workers_locked(set(self._slots))
        project_id = str(getattr(getattr(dispatcher, '_layout', None), 'project_id', '') or '')
        self._executor = executor_factory(
            self._run_agent,
            name=f'ccbd-residency-{project_id[:12]}' if project_id else 'ccbd-residency',
        )

    def can_claim(self, name, job_id=None):
        from ccbd.interactive_hibernation import retained

        if retained(getattr(self._dispatcher, '_layout', None), name):
            return False
        worker = self._workers.get(name)
        if worker is not None:
            return not self._closed and worker.can_claim(job_id)
        if self._dedicated:
            return self._ordinary_instance_claims(name)
        return True

    def _ordinary_instance_claims(self, name) -> bool:
        """No slot: an ordinary pane takes work; an instance a worker owns never does."""
        from . import managed, workers
        dispatcher = self._dispatcher
        if workers.selected(dispatcher, name) or managed.selected(dispatcher, name):
            return False
        if getattr(getattr(dispatcher._config, 'agents', {}).get(name), 'provider', '') == 'omp':
            # An ondemand OMP worker launch may hold no provider child; it is never an ordinary pane.
            if workers.retained(dispatcher, name):
                return False
            try:
                (dispatcher._layout.agent_dir(name) / 'hibernation.json').lstat()
            except FileNotFoundError:
                return True
            except OSError:
                return False
            return False
        return not managed.retained(dispatcher, name)

    def worker_control(self, name, job_id=None) -> dict[str, Any] | None:
        """Control identity of a resident worker that may run a job now; None for every other agent.

        Read by the execution service to address the worker's own task channel.
        Called before the claim it shares exactly what :meth:`can_claim` admits.
        Called after it, the job the worker was activated for must be the
        agent's active job; passing ``job_id`` narrows it to that exact job.
        """
        worker = self._workers.get(name)
        control = getattr(worker, 'control', None)
        if worker is None or not callable(control) or self._closed:
            return None
        return control(job_id)

    def private_worker(self, name) -> bool:
        """True for a non-OMP worker slot: the composer draft guard inspects an OMP pane alone. A native
        terminal child's own unsent draft is refused where it matters, by the slot's readiness and the supervisor."""
        from . import managed
        return isinstance(self._workers.get(name), managed.ManagedSlot)

    def _agent_mode(self, name):
        return OBSERVE_ONLY_MODE if self._workers and name not in self._workers else self._mode

    def notify(self, agent_name: str) -> None:
        """Transient post-admission hint. Never scans and never fails the caller.

        Called inside the dispatcher's committed admission path: a lost hint only
        delays the observation to the next reconciliation pass.
        """
        try:
            key = _slot_key(agent_name)
            with self._lock:
                if self._closed or key not in self._slots:
                    return
                self._executor.submit(key)
        except Exception:
            pass

    def reconcile(self) -> None:
        """Periodic cheap reconciliation. Runs inside the dispatcher tick and never fails it."""
        try:
            self._reconcile()
        except Exception:
            pass

    def close(self) -> None:
        """Fence every agent and stop the worker; a late result is dropped, never applied."""
        try:
            with self._lock:
                self._closed = True
                self._generation += 1
                for slot in self._slots.values():
                    slot.manual = None
            self._executor.close()
        except Exception:
            pass

    def observation_for(self, agent_name: str) -> dict[str, Any]:
        """Cached observation for a read path. Schedules nothing.

        The worker's presentation is published as it stands: a native opening's ``awaiting_user``,
        ``wake_timeout``, ``wake_failed`` and ``wake_blocked`` are the caller's to show, while a
        legacy worker's refused wake stays ``blocked`` as it always was.
        """
        try:
            key = _slot_key(agent_name)
        except Exception:
            key = str(agent_name or '')
        with self._lock:
            slot = self._slots.get(key)
            observation = slot.observation if slot is not None else None
            worker = self._workers.get(key)
        if observation is None:
            observation = ResidencyObservation.pending(key, mode=self._agent_mode(key))
        result = observation.to_payload()
        if worker is not None:
            result.update(presented(worker))
        return result

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                'mode': self._mode,
                'closed': self._closed,
                'generation': self._generation,
                'agents': len(self._slots),
                'deferred': sum(1 for slot in self._slots.values() if slot.failures),
                **self._executor.stats(),
            }

    def _reconcile(self) -> None:
        with self._lock:
            if self._closed:
                return
            now = self._monotonic()
            if now - self._last_pass_at < self._summary_interval_s:
                self._schedule_due_workers_locked(now)
                return
            self._last_pass_at = now
            self._sync_agents_locked()
            last = {name: slot.hint_fingerprint for name, slot in self._slots.items()}
        # The first pass knows no fingerprint, so it rebuilds every agent's
        # observation from durable state after a daemon restart.
        fingerprints = {name: hint_fingerprint(self._dispatcher, name) for name in last}
        with self._lock:
            if self._closed:
                return
            for name, fingerprint in fingerprints.items():
                slot = self._slots.get(name)
                if slot is None:
                    continue
                slot.hint_fingerprint = fingerprint
                if fingerprint != last[name] or self._worker_due_locked(name, now):
                    self._executor.submit(name)

    def schedule_due_workers(self) -> None:
        """Queue one run for every worker whose next probe is due: the maintenance heartbeat's share.

        ``reconcile`` runs only inside a dispatcher tick, which an idle daemon takes once
        per full heartbeat, so a resident worker judged that seldom would sleep long after
        its idle window. Every heartbeat in between may ask this instead: only the
        coordinator's own memory is read, under its lock and never waiting for it, and no
        ledger, store or worker is touched. A parked activation waits for the backoff it
        already owns and a manual operation for the run it queued; whatever else
        reconciliation does (a new agent, a changed fingerprint) stays with ``reconcile``.
        Never fails the heartbeat it runs in.
        """
        try:
            if not self._lock.acquire(blocking=False):
                return
            try:
                if not self._closed:
                    self._schedule_due_workers_locked(self._monotonic())
            finally:
                self._lock.release()
        except Exception:
            pass

    def _schedule_due_workers_locked(self, now) -> None:
        for name in self._workers:
            if self._worker_due_locked(name, now):
                self._executor.submit(name)

    def _worker_due_locked(self, name, now) -> bool:
        """Whether ``name``'s worker is due for a run that nothing else already owes; the caller holds the lock."""
        worker, slot = self._workers.get(name), self._slots.get(name)
        return (worker is not None and slot is not None and not slot.failures
                and slot.manual is None and worker.due(now))

    def _sync_agents_locked(self) -> None:
        agents = getattr(getattr(self._dispatcher, '_config', None), 'agents', None) or {}
        configured = {_slot_key(name) for name in agents}
        for name in configured - set(self._slots):
            self._slots[name] = _AgentSlot()
        # A removed agent has no slot, so an evaluation already reading for it
        # is fenced when it tries to publish.
        for name in set(self._slots) - configured:
            del self._slots[name]
            self._workers.pop(name, None)
        if self._dedicated:
            self._sync_workers_locked(configured)

    def _sync_workers_locked(self, configured: set[str]) -> None:
        """Bind each Agent to its configured worker or ordinary residency driver."""
        from ccbd.interactive_hibernation import retained as interactive_retained

        from . import interactive, managed
        from .workers import WorkerSlot, retained, selected
        for name in configured - self._workers.keys():
            if interactive_retained(getattr(self._dispatcher, '_layout', None), name):
                if interactive.selected(self._dispatcher, name):
                    self._workers[name] = interactive.InteractiveSlot(self, name)
            elif selected(self._dispatcher, name):
                self._workers[name] = WorkerSlot(self, name)
            elif managed.selected(self._dispatcher, name):
                self._workers[name] = managed.ManagedSlot(self, name)
            elif interactive.selected(self._dispatcher, name) and not retained(self._dispatcher, name):
                self._workers[name] = interactive.InteractiveSlot(self, name)
        self._mode = ACTIVATING_MODE if self._workers else OBSERVE_ONLY_MODE
        if self._workers and self._activator is None:
            self._activator = lambda obs: self._workers[obs.agent_name].activate(obs)

    def panel(self, action, agent=None) -> dict[str, Any]:
        """The residency panel's one call: a read-only status, or a manual sleep or wake.

        A status read answers from the cache and touches no worker. A sleep or wake is
        never run here: it is marked on the agent's slot for the executor key that runs
        the agent's demand attempts, so the two never meet, and the answer carries it
        as ``pending`` until its run records how it ended.
        """
        with self._lock:
            try:
                self._sync_agents_locked()
            except Exception:
                pass
            if action == 'status':
                return {'status': 'ok', 'agents': self._panel_agents_locked()}
            refusal = self._queue_manual_locked(action, agent)
            agents = self._panel_agents_locked()
        if refusal is not None:
            return {'status': 'blocked', 'reason': refusal, 'agents': agents}
        return {'status': 'accepted', 'agents': agents}

    def _panel_agents_locked(self) -> list[dict[str, Any]]:
        agents = getattr(getattr(self._dispatcher, '_config', None), 'agents', None) or {}
        rows = []
        for name, spec in agents.items():
            key = _slot_key(name)
            if key in self._slots:
                rows.append(agent_payload(name, spec, self._slots[key], self._workers.get(key)))
        return rows

    def interactive_worker(self, name) -> InteractiveSlot | None:
        """The interactive worker bound to ``name`` right now, or None when it has none; schedules nothing.

        A named restart captures it before proving the pane asleep and hands it back to
        :meth:`queue_retained_wake`, which refuses a worker replaced in between.
        """
        from .interactive import InteractiveSlot

        with self._lock:
            if self._closed:
                return None
            try:
                self._sync_agents_locked()
                key = _slot_key(name)
            except Exception:
                return None
            worker = self._workers.get(key)
            return worker if isinstance(worker, InteractiveSlot) else None

    def queue_retained_wake(self, name, worker) -> str | None:
        """Admit a named restart's wake of a pane the caller proved asleep; the refusal's code, or None once queued.

        Called under the maintenance and chain locks, with nothing proved slowly here: the
        worker captured by :meth:`interactive_worker` must still be the agent's own, the
        coordinator open and the slot idle. The wake then is the panel's own manual wake, on
        the agent's key and under its budgets, so a hotkey wake, a restart and queued demand
        never open the pane twice.
        """
        with self._lock:
            if self._closed:
                return 'closed'
            try:
                key = _slot_key(name)
            except Exception:
                return 'unknown_agent'
            if key not in self._slots:
                return 'unknown_agent'
            if self._workers.get(key) is not worker:
                return 'generation_changed'
            return self._queue_manual_locked('wake', key)

    def queue_foreground_open(self) -> dict[str, Any]:
        """Admit one foreground open of the project: the panel's own wake for every Agent an ``auto`` policy keeps asleep.

        Nothing is probed or started here. Each eligible Agent's wake is marked on its slot for
        the executor key that runs it, under the budgets every wake answers to, so a hotkey
        wake, a restart, queued demand and this open never open one instance twice. Skipped
        without a word: an ordinary pane, which keeps its own process; an explicit ``ondemand``,
        which only demand or a person opens; an Agent the policy stops or the lifecycle drains;
        one whose manual operation is pending, already awake, or whose opening an earlier wake
        owns. A slot still ``unknown`` after its mount is woken: its worker's authenticated
        status alone says whether anything is asleep. Only history a launch already holds is
        restored: an instance that never held a session, cold or never opened, is skipped by its
        worker (``never_opened``) and never started fresh, because no provider here proves it can
        put a fresh session back to sleep; such a pane waits for its first task or a person's
        wake. The answer is the panel's, with each queued wake ``pending`` until its run ends.
        """
        from provider_backends.residency import policy

        from .evaluate import policy_reason
        from .interactive import WAKE_AWAITING_USER, WAKE_BLOCKED, WAKE_TIMEOUT

        dispatcher = self._dispatcher
        with self._lock:
            if self._closed:
                return {'status': 'blocked', 'reason': 'closed', 'agents': []}
            try:
                self._sync_agents_locked()
            except Exception:
                pass
            stopping = lifecycle_stop_state(dispatcher)
            if stopping != 'running':
                return {'status': 'blocked', 'reason': f'lifecycle_{stopping}', 'agents': []}
            agents = getattr(getattr(dispatcher, '_config', None), 'agents', None) or {}
            # Nothing is asleep under these: an instance already awake, or an opening its own wake still owns.
            awake = frozenset({'resident', 'waking', WAKE_AWAITING_USER, WAKE_TIMEOUT, WAKE_BLOCKED})
            for name, spec in agents.items():
                key = _slot_key(name)
                slot, worker = self._slots.get(key), self._workers.get(key)
                if (slot is None or worker is None or slot.manual is not None
                        or (getattr(worker, 'panel_mode', None) or mode_of(spec)) != policy.AUTO
                        or worker.summary.get('residency_state') in awake
                        or policy_reason(dispatcher, key) is not None):
                    continue
                self._queue_manual_locked('wake', key, foreground=True)
            return {'status': 'accepted', 'agents': self._panel_agents_locked()}

    def _queue_manual_locked(self, action, agent, *, foreground: bool = False) -> str | None:
        """Mark a manual sleep or wake for the next run of its agent's key; the refusal's code when nothing was queued."""
        from .interactive import InteractiveSlot

        if action not in MANUAL_ACTIONS:
            return 'invalid_action'
        if self._closed:
            return 'closed'
        try:
            key = _slot_key(agent)
        except Exception:
            return 'unknown_agent'
        slot, worker = self._slots.get(key), self._workers.get(key)
        if slot is None:
            return 'unknown_agent'
        if worker is None:
            # An ordinary pane keeps its own process: no worker of ours could sleep or wake it.
            return 'not_worker'
        if slot.manual is not None:
            return 'busy'
        slot.manual, slot.manual_since, slot.manual_waits = action, self._monotonic(), 0
        slot.manual_foreground = foreground
        self._executor.submit(key, expedite=action == 'wake' and isinstance(worker, InteractiveSlot))
        return None

    def _run_agent(self, agent_name: str) -> None:
        with self._lock:
            slot = self._slots.get(agent_name)
            if slot is None or self._closed:
                return
            generation, attempts = self._generation, slot.attempts
            # A manual sleep or wake this run owes goes first; a demand attempt
            # queued behind it never runs beside it.
            manual = slot.manual if slot.manual is not None and not slot.manual_running else None
            foreground = slot.manual_foreground
            if manual is not None:
                slot.manual_running = True
        if manual is not None:
            from .interactive import InteractiveSlot

            self._manual(agent_name, generation, manual, foreground=foreground)
            with self._lock:
                current = self._slots.get(agent_name)
                if current is None or not self._current_locked(generation):
                    return
                if current.manual is not None and isinstance(self._workers.get(agent_name), InteractiveSlot):
                    # The native pane operation owns confirmation and failure
                    # rollback until its next scheduled run.
                    return
        try:
            observation = evaluate(
                self._dispatcher,
                agent_name,
                mode=self._agent_mode(agent_name),
                generation=generation,
                attempts=attempts,
                clock=self._clock,
            )
        except Exception as exc:
            self._defer(agent_name, generation, ResidencyReason.SCAN_ERROR, detail=type(exc).__name__)
            return
        if not self._record(agent_name, generation, observation):
            return
        worker = self._workers.get(agent_name)
        if not observation.actionable or observation.mode == OBSERVE_ONLY_MODE or (
            worker is not None and getattr(worker, 'panel_mode', None) is not None and worker.can_claim()
        ):
            if worker is not None:
                worker.observe(observation)
            self._settled(agent_name, generation)
            return
        self._activate(agent_name, generation, attempts)

    def _activate(self, agent_name: str, generation: int, attempts: int) -> None:
        project_budget, host_budget = self._budgets()
        permit = project_budget.try_acquire()
        host = host_budget.try_acquire() if permit is not None else None
        if permit is None or host is None:
            if permit is not None:
                permit.release()
            detail = f'project:{project_budget.state}' if permit is None else f'host:{host_budget.state}'
            waiting = (project_budget if permit is None else host_budget).state == 'busy'
            self._defer(agent_name, generation, ResidencyReason.BUDGET_WAIT, detail=detail, waiting=waiting)
            return
        try:
            attempts += 1
            if not self._begin_attempt(agent_name, generation, attempts):
                return
            # Re-read the head after the budget wait: a cancelled or finished
            # head must not be activated.
            fresh = self._reobserve(agent_name, generation, attempts)
            if fresh is None:
                return
            if not fresh.actionable:
                self._settled(agent_name, generation)
                return
            try:
                self._activator(fresh)
            except Exception as exc:
                from .interactive import InteractiveSlot
                from .workers import NativeBusy
                worker = self._workers.get(agent_name)
                self._defer(agent_name, generation, ResidencyReason.ACTIVATION_FAILED,
                            detail=type(exc).__name__, waiting=isinstance(exc, NativeBusy),
                            delay_limit=worker.transition_delay(exc) if isinstance(worker, InteractiveSlot) else None)
                return
            # Post-activation truth: a head cancelled or finished while the
            # activator ran is what the next reader must see.
            if self._reobserve(agent_name, generation, attempts) is not None:
                self._settled(agent_name, generation)
        finally:
            host.release()
            permit.release()

    def _budgets(self) -> tuple[SlotBudget, SlotBudget]:
        project_budget = self._project_budget
        host_budget = self._host_budget
        if project_budget is None or host_budget is None:
            layout = self._dispatcher._layout
            project_budget = project_budget or SlotBudget(layout.ccbd_dir / 'residency', slots=PROJECT_ACTIVATION_SLOTS)
            host_budget = host_budget or SlotBudget(host_budget_directory(), slots=HOST_ACTIVATION_SLOTS_PER_USER)
        return project_budget, host_budget

    def _manual(self, agent_name: str, generation: int, action: str, *, foreground: bool = False) -> None:
        """Run one manual sleep or wake and record how it ended; nothing it raises reaches the run after it."""
        from .interactive import InteractiveSlot, WAKE_TIMEOUT
        from .workers import Blocked

        reason, worker = None, self._workers.get(agent_name)
        try:
            if worker is None:
                raise Blocked('not_worker')
            if action == 'sleep':
                worker.sleep()
            else:
                self._manual_wake(worker, restore_only=foreground)
        except Exception as exc:
            if self._wait_for_opening(agent_name, generation, action, exc):
                return
            if foreground and self._wait_for_budget(agent_name, generation, exc):
                return
            # An opening past its deadline is ``wake_timeout``, not the code of its last probe.
            native_wake = action == 'wake' and isinstance(worker, InteractiveSlot)
            reason = WAKE_TIMEOUT if native_wake and worker.wake_expired() else blocked_reason(exc)
        with self._lock:
            slot = self._slots.get(agent_name)
            # Closed while it ran: a late result is dropped, never recorded.
            if slot is None or not self._current_locked(generation):
                return
            slot.manual, slot.manual_running, slot.manual_since = None, False, None
            slot.manual_foreground = False
            slot.last_action = action
            slot.last_result = 'ok' if reason is None else 'blocked'
            slot.last_reason = reason
            # The opening a refused wake gave up on: its late publication withdraws the refusal.
            slot.last_attempt = worker.wake.generation if reason is not None and native_wake else None

    def _manual_wake(self, worker, *, restore_only: bool = False) -> None:
        """A wake no demand asked for, under the budgets every wake answers to.

        ``restore_only`` is the foreground open's: the worker may restore the history its launch
        already holds, and may not open a fresh session for an instance that never had one.
        """
        from .workers import Blocked

        project_budget, host_budget = self._budgets()
        permit = project_budget.try_acquire()
        host = host_budget.try_acquire() if permit is not None else None
        if permit is None or host is None:
            budget = project_budget if permit is None else host_budget
            if permit is not None:
                permit.release()
            raise Blocked(f'budget_{budget.state}')
        try:
            if restore_only:
                worker.activate(None, restore_only=True)
            else:
                worker.activate(None)
        finally:
            host.release()
            permit.release()

    def _wait_for_budget(self, agent_name: str, generation: int, exc: Exception) -> bool:
        """Keep the wake a foreground open asked for queued while every budget slot is held; True means nothing is recorded yet.

        A manual wake refused by a busy budget is over. A foreground open asks for every eligible
        Agent at once, under host budgets other projects' daemons share, and would otherwise leave
        all but the first asleep. The retry waits on the agent's own key with the backoff a parked
        activation gets, at most ``max_failures`` times; the slot keeps its manual mark, so no
        second wake is queued and nothing else interleaves. True means nothing is recorded yet.
        """
        from .workers import Blocked

        if not isinstance(exc, Blocked) or not str(exc).startswith('budget_'):
            return False
        with self._lock:
            slot = self._slots.get(agent_name)
            if slot is None or not slot.manual_foreground or not self._current_locked(generation):
                return False
            if slot.manual_waits >= self._backoff.max_failures:
                return False
            slot.manual_waits += 1
            slot.manual_running = False
            self._executor.submit(agent_name, delay_s=self._backoff.delay(slot.manual_waits))
            return True

    def _wait_for_opening(self, agent_name: str, generation: int, action: str, exc: Exception) -> bool:
        """Keep a manual wake pending while its worker is still opening the instance it acknowledged.

        The wake is never repeated: each retry only waits for that opening and
        publishes it. The wait ends with the opening, settled or failed, or at the
        limit every supervised opening has: a native pane's own deadline, which a
        verified question suspends, or the manual operation's for any other worker.
        True means nothing is recorded yet.
        """
        from . import interactive, managed
        from .workers import NativeBusy

        if not isinstance(exc, NativeBusy):
            return False
        worker = self._workers.get(agent_name)
        native_pane = isinstance(worker, interactive.InteractiveSlot)
        if action != 'wake' and not native_pane:
            return False
        with self._lock:
            slot = self._slots.get(agent_name)
            if slot is None or not self._current_locked(generation):
                return True
            if native_pane and action == 'wake':
                if str(exc) == 'awaiting_user':
                    # A verified keyboard handoff is not a stalled provider start: keep observing it closely.
                    slot.manual_waits = 0
                expired = worker.wake_expired()
            else:
                expired = self._monotonic() - slot.manual_since >= managed.OPEN_LIMIT_S
            if expired:
                return False
            slot.manual_running = False
            if native_pane and (limit := worker.transition_delay(exc)) is not None:
                slot.manual_waits = 0
                delay = min(self._backoff.delay(1), limit)
            else:
                slot.manual_waits += 1
                delay = self._backoff.delay(slot.manual_waits)
            self._executor.submit(agent_name, delay_s=delay)
            return True

    def _opening_over(self, agent_name: str, generation: int) -> None:
        """A native opening published or was replaced: a manual wake refused over that very opening is history."""
        with self._lock:
            slot = self._slots.get(agent_name)
            if (slot is not None and slot.last_result == 'blocked' and slot.last_action == 'wake'
                    and slot.last_attempt == generation):
                slot.last_action = slot.last_result = slot.last_reason = slot.last_attempt = None

    def _record(self, agent_name: str, generation: int, observation: ResidencyObservation) -> bool:
        """Publish an evaluation unless the generation moved past it."""
        with self._lock:
            slot = self._slots.get(agent_name)
            if slot is None or not self._current_locked(generation):
                return False
            slot.observation = observation
            return True

    def _begin_attempt(self, agent_name: str, generation: int, attempts: int) -> bool:
        with self._lock:
            slot = self._slots.get(agent_name)
            if slot is None or not self._current_locked(generation):
                return False
            slot.attempts = attempts
            return True

    def _reobserve(self, agent_name: str, generation: int, attempts: int) -> ResidencyObservation | None:
        """Evaluate again and publish; None when the generation fenced it or the read failed."""
        try:
            observation = evaluate(
                self._dispatcher,
                agent_name,
                mode=self._agent_mode(agent_name),
                generation=generation,
                attempts=attempts,
                clock=self._clock,
            )
        except Exception as exc:
            self._defer(agent_name, generation, ResidencyReason.SCAN_ERROR, detail=type(exc).__name__)
            return None
        return observation if self._record(agent_name, generation, observation) else None

    def _settled(self, agent_name: str, generation: int) -> None:
        with self._lock:
            slot = self._slots.get(agent_name)
            if slot is None or not self._current_locked(generation):
                return
            slot.failures = 0
            slot.attempts = 0

    def _current_locked(self, generation: int) -> bool:
        return not self._closed and self._generation == generation

    def _defer(self, agent_name: str, generation: int, reason: ResidencyReason, *, detail: str,
               waiting: bool = False, delay_limit: float | None = None) -> None:
        """Record why the attempt was deferred and schedule the backoff retry."""
        observed_at = self._clock()
        with self._lock:
            slot = self._slots.get(agent_name)
            if slot is None or not self._current_locked(generation):
                return
            # A held permit or a resident still processing a persisted reply
            # can outlive the launch retry window. Re-observe the mailbox at
            # capped intervals; actual startup and identity failures still park.
            waiting = waiting and agent_name in self._workers
            if delay_limit is not None:
                slot.failures = 1
                delay = min(self._backoff.delay(slot.failures), delay_limit)
            else:
                slot.failures = min(slot.failures + 1, self._backoff.max_failures + 1)
                delay = self._backoff.delay(slot.failures)
            retry = waiting or slot.failures <= self._backoff.max_failures
            base = slot.observation or ResidencyObservation.pending(agent_name, mode=self._mode)
            slot.observation = replace(
                base,
                reason=reason,
                actionable=False,
                observed_at=observed_at,
                generation=generation,
                next_attempt_in_s=delay if retry else None,
                detail=detail,
            )
            if retry:
                self._executor.submit(agent_name, delay_s=delay)


__all__ = ['DEFAULT_SUMMARY_INTERVAL_S', 'BackoffPolicy', 'ResidencyCoordinator']
