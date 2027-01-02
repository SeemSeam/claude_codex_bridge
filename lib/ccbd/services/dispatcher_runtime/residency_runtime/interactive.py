"""Residency of an existing pane without changing its execution route."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
import os
import sys

from agents.models import RuntimeMode
from ccbd import interactive_hibernation
from ccbd import interactive_hibernation_restart
from provider_backends.residency import policy, recovery_goal, wake_receipt
from provider_backends.residency.frontend_pane import FrontendPane
from provider_backends.residency.native_pane import NativeConflict, PROVIDERS, exited
from storage.atomic import atomic_write_json
from terminal_runtime.retained_frame import read_record

from ..lifecycle_start_runtime.recovery import dispatch_suspended
from .evaluate import gate_reason, policy_reason
from .models import ResidencyReason
from . import managed
from .workers import Blocked, NativeBusy, WorkerSlot, _read, quiet, require


def auto_policy(dispatcher, name):
    spec = dispatcher._config.agents[name]
    section = getattr(dispatcher._config, 'residency', None)
    env = getattr(spec, 'env', {})
    return (getattr(section, 'default_mode', policy.AUTO) == policy.AUTO
            and (getattr(spec, 'native_residency', False)
                 or (policy.ENV_NAME not in env and policy.LEGACY_OMP_ENV_NAME not in env)))


def selected(dispatcher, name):
    if sys.platform != 'linux':
        return False
    spec = dispatcher._config.agents[name]
    provider = getattr(spec, 'provider', '')
    retained = interactive_hibernation.retained(dispatcher._layout, name)
    if provider in {'opencode', 'claude', 'codex'} and not (retained or getattr(spec, 'native_residency', False)):
        return False
    return provider in PROVIDERS and (retained or (
        getattr(spec, 'runtime_mode', None) == RuntimeMode.PANE_BACKED and not getattr(spec, 'dispatch_disabled', False)
        and str(getattr(spec, 'role', '')).lower() != 'frontdesk' and name.lower() != 'frontdesk'
        and getattr(spec, 'provider_command_template', None) is None and auto_policy(dispatcher, name)
    ))


_SNAPSHOT_FIELDS = ('runtime_instance_id', 'session_id', 'leaf_id', 'branch_generation', 'activity_epoch')
_TRANSITION_PROBE_S = 0.25
_FAST_TRANSITION_WINDOW_S = 5.0
_TRANSITION_REASONS = frozenset({'sleep_in_progress', 'wake_in_progress'})

# Presentation states of a native opening, the sidebar's own vocabulary.
WAKE_AWAITING_USER = 'awaiting_user'
WAKE_TIMEOUT = 'wake_timeout'
WAKE_FAILED = 'wake_failed'
WAKE_BLOCKED = 'wake_blocked'
# States in which asking for a wake starts a genuine opening: the record is parked again. An
# opening still standing (waking, awaiting a user, past its deadline or blocked on a proof) is
# not woken twice; its record stays ``waking`` until it publishes or is proved failed.
_WAKE_ACTIONS = frozenset({'hibernated', 'blocked', WAKE_FAILED})


def _without_receipt(saved):
    return {key: value for key, value in saved.items() if key != wake_receipt.RECEIPT_KEY}


@dataclass
class WakeOpening:
    """The opening a slot last started or adopted, judged against one monotonic deadline.

    ``started_at`` is None while no opening is in progress. ``outcome`` is what the opening
    settled as: ``wake_timeout`` once its deadline passed without readiness or a verified
    question, ``wake_failed`` once its failure was confirmed, ``wake_blocked`` while a safety
    proof is refused. ``waiting`` is the verified native question the last probe saw; it starts
    the deadline over for as long as it keeps coming. A new opening begins from none of it,
    and so does a publication.
    """

    generation: int = 0
    started_at: float | None = None
    outcome: str | None = None
    reason: str | None = None
    waiting: bool = False

    def begin(self, now: float) -> None:
        self.generation += 1
        self.reset(now)

    def reset(self, started_at: float | None = None) -> None:
        self.started_at, self.outcome, self.reason, self.waiting = started_at, None, None, False


class WakeFailed(Blocked):
    """An opening whose failure is confirmed: the abandoned wake was proved and the record rolled back to sleep."""

    def __init__(self):
        super().__init__(WAKE_FAILED)


class InteractiveSlot:
    def __init__(self, coordinator, name):
        self.owner = coordinator
        self.d = coordinator._dispatcher
        self.now = coordinator._monotonic
        self.name = name
        self.path = interactive_hibernation.record_path(self.d._layout, name)
        self.idle_s, self.probe_interval = WorkerSlot._timing(self.d)
        self.next_probe = self.now()
        self.sample = None
        self._fast_probe_until = 0.0
        self.wake = WakeOpening()
        self.summary = {'residency_state': 'unknown'}

    @property
    def panel_mode(self):
        return policy.AUTO if auto_policy(self.d, self.name) else policy.ALWAYS

    def can_claim(self, _candidate=None):
        return not interactive_hibernation.retained(self.d._layout, self.name)

    def due(self, now):
        return now >= self.next_probe

    def _phase(self, phase, reason=None):
        # The presentation of an opening that has not published is its cached evidence, not the
        # bare phase: a settled deadline or confirmed failure, a refused proof, or a verified question.
        outcome, state = self.wake.outcome, phase
        if outcome in {WAKE_TIMEOUT, WAKE_FAILED}:
            state = reason = outcome
        elif phase == 'waking':
            if outcome == WAKE_BLOCKED:
                state, reason = outcome, self.wake.reason
            elif self.wake.waiting:
                state = WAKE_AWAITING_USER
        self.summary = {'residency_state': state, 'residency_reason': reason}
        if state in _WAKE_ACTIONS:
            self.summary['residency_action'] = 'wake'

    def _begin_wake(self):
        """A new opening starts now; the last one's outcome, and a wake refused over it, are history."""
        previous = self.wake.generation
        self.wake.begin(self.now())
        self.owner._opening_over(self.name, previous)

    def _adopt_wake(self):
        """An opening this slot did not start, a record found already ``waking``, is judged from now on."""
        if self.wake.started_at is None:
            self._begin_wake()

    def _wake_pending(self, reason):
        """How the current opening stands after a probe that published nothing; shown until the next.

        A verified question starts the deadline over and withdraws a settled timeout. An ordinary
        reprobe past the deadline is ``wake_timeout`` until fresh question evidence, a confirmed
        failure or a new opening; a refused safety proof shows its code until the next probe.
        """
        wake, now = self.wake, self.now()
        if reason == 'awaiting_user':
            wake.started_at, wake.outcome, wake.waiting = now, None, True
        else:
            wake.waiting = False
            if wake.outcome != WAKE_FAILED:
                wake.outcome = WAKE_TIMEOUT if now >= wake.started_at + managed.OPEN_LIMIT_S else None
        self._phase('waking')

    def wake_expired(self):
        """Whether the current opening's deadline passed without readiness or a verified question."""
        return self.wake.outcome == WAKE_TIMEOUT

    def _binding(self):
        return interactive_hibernation_restart.mounted_binding(self.d, self.name)

    def _identity(self, binding):
        return interactive_hibernation_restart.identity(binding, self.d._registry.spec_for(self.name))

    def _guard(self):
        d, name = self.d, self.name
        require(not self.owner._closed and not gate_reason(d, name) and not policy_reason(d, name)
                and not dispatch_suspended(d), 'dispatch_blocked')
        lease = _read(d._layout.ccbd_lease_path)
        require(lease.get('ccbd_pid') == os.getpid() and lease.get('mount_state') == 'mounted'
                and lease.get('project_id') == d._layout.project_id, 'lease_conflict')

    def _transition(self):
        return self.d._runtime_transition_lock or nullcontext()

    def _load(self, binding):
        try:
            saved = read_record(self.path)
        except FileNotFoundError:
            return None
        require(isinstance(saved, dict) and saved.get('binding') == self._identity(binding)
                and saved.get('phase') in ('quiescing', 'hibernated', 'waking'), 'checkpoint_owner_changed')
        return saved

    def _save(self, saved, phase):
        # A receipt vouches only for the waking intent it was persisted with. Any
        # other phase, above all a rollback to hibernated, must not carry one.
        if phase != 'waking':
            saved = _without_receipt(saved)
        atomic_write_json(self.path, {**saved, 'phase': phase})
        if phase == 'waking':
            self._adopt_wake()  # a start persists once, or a gated intent and child receipt under one deadline
        else:
            self.wake.reset()
        if phase in {'quiescing', 'waking'}:
            self._fast_probe_until = self.now() + _FAST_TRANSITION_WINDOW_S
        self._phase(phase)

    def _persist_wake_receipt(self, saved):
        """Durable callback a gated wake waits on before the relay may commit its child.

        On the eligible path it is also the only writer of the ``waking``
        record: the versioned intent comes first, and ``persist(None)`` is the
        unversioned record a relay without the barrier gets before its legacy
        wake. A negotiation that fails before either leaves the record as it was.
        """
        def persist(receipt):
            self._guard()
            record = {**saved, wake_receipt.RECEIPT_KEY: receipt} if receipt is not None else _without_receipt(saved)
            self._save(record, 'waking')
        return persist

    def _prove_wake_abandoned(self, saved, *, relay_alive):
        """A receipt is dropped only on strict proof that the gated child and its whole session are gone.

        A live relay vouches only for its own child; a dead pane requires the
        full abandoned-wake proof before anything is repainted or respawned. A
        refusal raises ``Blocked`` and leaves the record untouched.
        """
        if wake_receipt.RECEIPT_KEY not in saved:
            return
        try:
            if relay_alive:
                wake_receipt.verify_wake_child_gone(saved)
            else:
                wake_receipt.verify_abandoned_wake(saved)
        except NativeConflict as exc:
            raise Blocked(exc.reason) from exc

    def transition_delay(self, exc):
        if (isinstance(exc, NativeBusy) and str(exc) in _TRANSITION_REASONS
                and self.now() < self._fast_probe_until):
            return _TRANSITION_PROBE_S
        return None

    def observe(self, obs):
        self.next_probe = self.now() + self.probe_interval
        if obs.reason is not ResidencyReason.IDLE or obs.pending_count or obs.summary_drift:
            self.sample = None
            return
        try:
            self._guard()
            binding = self._binding()
            saved = self._load(binding)
            if saved:
                with self._transition():
                    self._guard()
                    self._observe_saved(self._binding(), saved)
                return
            self._phase('resident')
            probe, ancestry = self._idle(binding)
            key = (ancestry, probe.get('terminal_input_epoch'), *(probe[k] for k in _SNAPSHOT_FIELDS))
            now = self.now()
            if not self.sample or self.sample[0] != key:
                self.sample = key, now
            if self.panel_mode == policy.AUTO:
                deadline = self.sample[1] + self.idle_s
                if now >= deadline:
                    self._sleep(binding, probe, ancestry, self.idle_s)
                else:
                    self.next_probe = min(self.next_probe, deadline)
        except NativeBusy:
            self.sample = None
        except Exception as exc:
            self.sample = None
            self._failure(exc)

    def _failure(self, exc):
        reason = str(exc) if isinstance(exc, (Blocked, NativeConflict)) else type(exc).__name__.lower()
        if isinstance(exc, WakeFailed):
            # Proven and already written back to sleep: the one failure a retry may follow.
            self.wake.outcome, self.wake.waiting = WAKE_FAILED, False
            self._phase('hibernated')
        elif self.wake.started_at is not None:
            # A refused proof, an unexpected relay phase or an unproved failure while the opening stands: the fence stays.
            self.wake.outcome, self.wake.reason, self.wake.waiting = WAKE_BLOCKED, reason, False
            self._phase('waking')
        else:
            state = 'blocked' if interactive_hibernation.retained(self.d._layout, self.name) else 'resident'
            self._phase(state, reason)

    def _idle(self, binding):
        self._check_sleep_pane(binding)
        probe, ancestry = binding.native('interactive_probe')
        require(probe.get('state') == 'idle', probe.get('reason') or 'native_unknown')
        require(probe.get('terminal_input_quiet', True), 'input_active')
        return probe, ancestry

    @staticmethod
    def _check_sleep_pane(binding):
        _, dead, _, in_mode, attached = binding.pane_state()
        require(not dead and not in_mode, 'pane_conflict')
        require(not attached or binding.uses_pane_terminal, 'terminal_attached')

    def sleep(self):
        try:
            require(self.panel_mode == policy.AUTO, 'sleep_disabled')
            self._guard()
            binding = self._binding()
            if saved := self._load(binding):
                self._confirm_exit(binding, saved)
            else:
                probe, ancestry = self._idle(binding)
                self._sleep(binding, probe, ancestry, 0)
        except NativeBusy:
            raise
        except Exception as exc:
            self._failure(exc)
            if isinstance(exc, (Blocked, NativeConflict)) and str(exc) == 'snapshot_conflict' and not self.path.exists():
                # The relay thawed before any sleep intent was recorded.
                # Retry against a fresh sample within the manual action's deadline.
                raise NativeBusy('snapshot_conflict') from exc
            raise Blocked(self.summary['residency_reason']) from exc

    def _sleep(self, binding, probe, ancestry, delay):
        checkpoint = binding.checkpoint(probe)
        binding.restart_command(checkpoint)
        with self._transition():
            self._commit_sleep(binding, probe, ancestry, delay, checkpoint)

    def _commit_sleep(self, binding, probe, ancestry, delay, checkpoint):
        d = self.d
        saved = dict(binding=self._identity(binding), ancestry=ancestry, checkpoint=checkpoint,
                     runtime_instance_id=probe['runtime_instance_id'], phase='quiescing')
        terminal = {}
        if binding.uses_pane_terminal:
            require(len(ancestry) > 1, 'pane_process_unknown')
            saved.update(terminal_pid=ancestry[-1][0], ancestry=ancestry[:-1])
            terminal['terminal_input_epoch'] = probe['terminal_input_epoch']

        def commit():
            with d._chain_transition_lock:
                self._guard()
                require(self._binding().launch == binding.launch and not self._load(binding), 'generation_changed')
                quiet(d, self.name, d._registry.get(self.name), delay, never_routed=True)
                self._check_sleep_pane(binding)
                if isinstance(binding, FrontendPane):
                    require(binding.checkpoint(probe) == checkpoint, 'snapshot_conflict')
                saved['frame'] = binding.capture_frame()
                self._save(saved, 'quiescing')

        # A new submission after the intent is saved stays queued behind the claim fence.
        answer = binding.exit(ancestry, commit=commit, session_path=probe.get('session_path'),
                              **{key: probe[key] for key in _SNAPSHOT_FIELDS}, **terminal)
        if answer.get('state') == 'blocked':
            require(answer.get('runtime_instance_id') == saved['runtime_instance_id'], 'pane_conflict')
            if 'frame' in saved:
                self.path.unlink()
            raise Blocked(answer.get('reason') or 'native_busy')
        require(answer.get('state') == 'exiting', 'sleep_not_confirmed')
        self.sample = None
        self.next_probe = self.now()
        self._confirm_exit(binding, saved)

    def _confirm_exit(self, binding, saved):
        pid, dead, code, _ = binding.pane()
        if saved.get('terminal_pid'):
            require(pid == saved['terminal_pid'], 'frame_pane_changed')
            if dead:
                require(saved['phase'] == 'hibernated' and exited(saved['ancestry'])
                        and binding.checkpoint(saved['checkpoint']) == saved['checkpoint'], 'sleep_not_confirmed')
                binding.paint_frame(self.path)
                restored = binding.wait_for_frame(self.path)
                self._save({**saved, 'terminal_pid': restored, 'sleep_pane_pid': restored}, 'hibernated')
                raise NativeBusy('sleep_in_progress')
            phase = binding.terminal_status()['phase']
            if phase == 'quiescing':
                raise NativeBusy('sleep_in_progress')
            if phase == 'resident' and saved['phase'] == 'quiescing':
                probe, ancestry = binding.native('interactive_probe')
                require(ancestry[:-1] == saved['ancestry']
                        and probe['runtime_instance_id'] == saved['runtime_instance_id'], 'pane_conflict')
                # Closing the reservation socket before committing leaves
                # the original editor running and thaws its input.
                self.path.unlink()
                raise Blocked('sleep_not_confirmed')
            require(phase == 'parked' and exited(saved['ancestry'])
                    and binding.checkpoint(saved['checkpoint']) == saved['checkpoint'], 'sleep_not_confirmed')
            if saved['phase'] != 'hibernated':
                # The relay is now parked and can no longer change the
                # pane. Seal the final tmux cells after pending output drains.
                frame = binding.capture_frame()
                self._save({**saved, 'frame': frame, 'sleep_pane_pid': pid}, 'hibernated')
            else:
                self._phase('hibernated')
            return
        if not dead or not exited(saved['ancestry']):
            raise NativeBusy('sleep_in_progress')
        require(code == '0' and binding.checkpoint(saved['checkpoint']) == saved['checkpoint'], 'sleep_not_confirmed')
        if saved.get('frame') is not None:
            if pid == saved['ancestry'][-1][0]:
                binding.paint_frame(self.path)
                raise NativeBusy('sleep_in_progress')
            require(binding.confirm_frame(self.path) == pid, 'frame_pane_changed')
            if saved['phase'] == 'hibernated':
                require(saved.get('sleep_pane_pid') == pid, 'frame_pane_changed')
            else:
                saved['sleep_pane_pid'] = pid
        if saved['phase'] != 'hibernated':
            self._save(saved, 'hibernated')
        else:
            self._phase('hibernated')

    def _observe_saved(self, binding, saved):
        waking = saved['phase'] == 'waking'
        try:
            if waking:
                self._adopt_wake()
                pid, dead, _, _ = binding.pane()
                if dead:
                    self._restore_failed_wake(binding, saved, pid)
                    raise NativeBusy('wake_in_progress')
                if binding.uses_pane_terminal:
                    self._require_waking_terminal(binding, saved, pid)
                self._confirm_wake(binding, saved)
            else:
                self._confirm_exit(binding, saved)
        except NativeBusy as exc:
            if waking:
                self._wake_pending(str(exc))
            else:
                self._phase(saved['phase'])
            if (delay := self.transition_delay(exc)) is not None:
                self.next_probe = min(self.next_probe, self.now() + delay)

    def _admit_keyboard(self, binding, saved):
        """Make the human keyboard the waking child's before anything is read from the screen.

        Invariant: the receipt of the gated wake names the live relay and the very child the
        daemon probed, and the record and history are unchanged since the wake began. Under the
        chain lock the relay is then asked, idempotently, to let only the keys pressed from now
        on reach that child; the draft held so far stays with the relay. No screen, menu, cursor
        or wording is consulted, so an unrecognized layout blocks the composer, never the
        keyboard. Returns whether the keyboard is the child's. An active turn establishes no
        handoff and is probed again; a relay without the capability changes nothing and leaves
        the decision to the composer probe that follows. Nothing is published, claimed or
        removed here.
        """
        try:
            observed, _ = binding.handoff()
        except OSError as exc:
            raise NativeBusy('wake_in_progress') from exc
        except NativeConflict as exc:
            if exc.reason == 'editor_unavailable':
                raise NativeBusy('wake_in_progress') from exc
            raise
        require(observed['runtime_instance_id'] and observed['runtime_instance_id'] != saved['runtime_instance_id'],
                'unexpected_instance')
        with self.d._chain_transition_lock:
            self._guard()
            require(self._load(binding) == saved, 'resume_mismatch')
            require(binding.checkpoint(observed) == saved['checkpoint'], 'resume_mismatch')
            pid, dead, _, _ = binding.pane()
            require(not dead, 'pane_conflict')
            wake_receipt.verify_live_wake(saved, pid, observed['pid'])
            if observed['active']:
                raise NativeBusy('wake_in_progress')
            if observed.get('human_input_supported') is not True:
                return False
            if not binding.admit_human_input(observed):
                raise NativeBusy('wake_in_progress')
            return True

    def _confirm_wake(self, binding, saved):
        gated = wake_receipt.RECEIPT_KEY in saved
        admitted = self._admit_keyboard(binding, saved) if gated else False
        try:
            probe, _ = binding.native('interactive_probe')
        except OSError as exc:
            raise NativeBusy('wake_in_progress') from exc
        except NativeConflict as exc:
            if exc.reason == 'editor_unavailable':
                raise NativeBusy('wake_in_progress') from exc
            raise
        if not probe.get('session_id') or probe.get('reason') in {'input_active', 'native_busy'}:
            raise NativeBusy('wake_in_progress')
        require(probe.get('runtime_instance_id') and probe['runtime_instance_id'] != saved['runtime_instance_id'],
                'unexpected_instance')
        before = saved['checkpoint']
        after = binding.checkpoint(probe)
        # Pi's adapter proves the saved history itself: a resume may re-emit only its startup
        # metadata into a journal that had no messages. Every other provider keeps the exact match.
        require({**after, 'leaf_id': before['leaf_id']} == before
                or (binding.runtime.provider == 'pi' and binding.matches_wake_checkpoint(before, probe)),
                'resume_mismatch')
        # An authenticated draft proves the original editor is up. Provider
        # dispatch still waits for an empty native composer before submitting.
        composer_has_draft = probe.get('reason') in {'editor_draft', 'draft_pending'}
        awaiting = probe.get('reason') == 'awaiting_user'
        require(probe.get('ingress_ready') is True or composer_has_draft or awaiting, 'native_not_ready')
        with self.d._chain_transition_lock:
            self._guard()
            refreshed = self.d._runtime_service.refresh_provider_binding(self.name, recover=False)
            require(refreshed and refreshed.pane_state == 'alive' and refreshed.pane_id == binding.runtime.pane_id,
                    'runtime_unknown')
            if awaiting:
                # Diagnostic evidence of the native question the keyboard handoff serves;
                # without an admitted keyboard nobody could answer it. Keep the claim fence
                # and wake receipt until the editor is ready.
                require(admitted, 'keyboard_handoff_unsupported' if gated else 'wake_receipt_missing')
                require(binding.runtime.provider == 'codex' and binding.uses_pane_terminal
                        and not binding.app_server and probe.get('ingress_ready') is False
                        and before == after and self._load(binding) == saved, 'resume_mismatch')
                raise NativeBusy('awaiting_user')
            if frame := saved.get('frame'):
                binding.restore_exit_format(frame)
            if binding.uses_pane_terminal and not binding.publish_wake(probe):
                raise NativeBusy('wake_in_progress')
            self.path.unlink()
        self.sample = None
        opening = self.wake.generation
        self.wake.reset()
        self.owner._opening_over(self.name, opening)
        self._phase('resident')

    def activate(self, _observation, *, restore_only=False):
        """Open the sealed pane.

        ``restore_only`` is the foreground open's, a wake nobody asked for by name. A native pane is
        only ever woken from its own record, and that wake never spends the operator's one-shot
        recovery grant: a pane a grant is addressed to refuses it, and the grant stays whole.
        """
        scope = recovery_goal.withheld() if restore_only else nullcontext()
        try:
            with self._transition(), scope:
                self._activate()
        except NativeBusy as exc:
            if self.wake.started_at is not None:
                self._wake_pending(str(exc))
            raise
        except Exception as exc:
            self._failure(exc)
            raise Blocked(self.summary['residency_reason']) from exc

    def _activate(self):
        self._guard()
        binding = self._binding()
        if not (saved := self._load(binding)):
            return
        pid, dead, code, _ = binding.pane()
        if saved['phase'] == 'waking' and not dead:
            self._adopt_wake()
            if binding.uses_pane_terminal:
                self._require_waking_terminal(binding, saved, pid)
            self._confirm_wake(binding, saved)
            return
        if saved['phase'] != 'waking':
            self._confirm_exit(binding, saved)
        else:
            self._restore_failed_wake(binding, saved, pid)
            require(code == '0', 'wake_failed')
        # The start below is one opening whatever the record went through before it.
        self.wake.reset()
        gated = bool(saved.get('terminal_pid') and not dead and getattr(binding, 'wake_barrier', False))
        if not gated:
            # Outside the gated path the waking record is still written first and
            # never carries a stale receipt; the gated wake persists its own intent.
            self._save(_without_receipt(saved), 'waking')
        if saved.get('terminal_pid') and not dead:
            binding.wake_terminal(saved['checkpoint'], persist=self._persist_wake_receipt(saved) if gated else None)
        else:
            binding.respawn(saved['checkpoint'])
        raise NativeBusy('wake_in_progress')

    def _require_waking_terminal(self, binding, saved, pid):
        try:
            phase = binding.terminal_status()['phase']
        except OSError as exc:
            raise NativeBusy('wake_in_progress') from exc
        if phase in {'parked', 'wake_failed'}:
            # The relay vouches only for its own child; a survivor of its session forbids the rollback.
            self._prove_wake_abandoned(saved, relay_alive=True)
            checkpoint = saved['checkpoint']
            require(binding.checkpoint(checkpoint) == checkpoint, 'history_changed')
            if phase == 'wake_failed':
                require(binding.terminal_call('repaint')['phase'] == 'parked', 'wake_failed')
            self._save({**saved, 'terminal_pid': pid, 'sleep_pane_pid': pid}, 'hibernated')
            raise WakeFailed()
        require(phase in {'waking', 'resident'}, 'wake_failed')

    def _restore_failed_wake(self, binding, saved, pid):
        # Nothing is repainted or respawned over a wake whose provider may still run.
        self._prove_wake_abandoned(saved, relay_alive=False)
        if pid == saved.get('sleep_pane_pid', saved['ancestry'][-1][0]):
            return  # The sleeping renderer still owns the pane. No wake process has replaced it.
        checkpoint = saved['checkpoint']
        require(saved.get('frame') and binding.checkpoint(checkpoint) == checkpoint, 'history_changed')
        if binding.started_with(binding.restart_command(checkpoint)):
            binding.paint_frame(self.path)
        else:
            require(binding.frame_pane(self.path), 'frame_pane_changed')
        restored = binding.wait_for_frame(self.path)
        saved = {**saved, 'sleep_pane_pid': restored}
        if binding.uses_pane_terminal:
            saved['terminal_pid'] = restored
        self._save(saved, 'hibernated')
        raise WakeFailed()
