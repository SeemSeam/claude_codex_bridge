"""Residency of an existing pane without changing its execution route."""
from __future__ import annotations

from contextlib import nullcontext
import os
import sys

from agents.models import RuntimeMode
from ccbd import interactive_hibernation
from ccbd import interactive_hibernation_restart
from provider_backends.residency import policy
from provider_backends.residency.frontend_pane import FrontendPane
from provider_backends.residency.native_pane import NativeConflict, PROVIDERS, exited
from storage.atomic import atomic_write_json
from terminal_runtime.retained_frame import read_record

from ..lifecycle_start_runtime.recovery import dispatch_suspended
from .evaluate import gate_reason, policy_reason
from .models import ResidencyReason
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
        self.summary = {'residency_state': 'unknown'}

    @property
    def panel_mode(self):
        return policy.AUTO if auto_policy(self.d, self.name) else policy.ALWAYS

    def can_claim(self, _candidate=None):
        return not interactive_hibernation.retained(self.d._layout, self.name)

    def due(self, now):
        return now >= self.next_probe

    def _phase(self, state, reason=None):
        self.summary = {'residency_state': state, 'residency_reason': reason}
        if state in {'hibernated', 'blocked'}:
            self.summary['residency_action'] = 'wake'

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
        atomic_write_json(self.path, {**saved, 'phase': phase})
        if phase in {'quiescing', 'waking'}:
            self._fast_probe_until = self.now() + _FAST_TRANSITION_WINDOW_S
        self._phase(phase)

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
        try:
            if saved['phase'] == 'waking':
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
            self._phase(saved['phase'])
            if (delay := self.transition_delay(exc)) is not None:
                self.next_probe = min(self.next_probe, self.now() + delay)

    def _confirm_wake(self, binding, saved):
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
        require({**after, 'leaf_id': before['leaf_id']} == before, 'resume_mismatch')
        # An authenticated draft proves the original editor is up. Provider
        # dispatch still waits for an empty native composer before submitting.
        composer_has_draft = probe.get('reason') in {'editor_draft', 'draft_pending'}
        require(probe.get('ingress_ready') is True or composer_has_draft, 'native_not_ready')
        with self.d._chain_transition_lock:
            self._guard()
            refreshed = self.d._runtime_service.refresh_provider_binding(self.name, recover=False)
            require(refreshed and refreshed.pane_state == 'alive' and refreshed.pane_id == binding.runtime.pane_id,
                    'runtime_unknown')
            if frame := saved.get('frame'):
                binding.restore_exit_format(frame)
            if binding.uses_pane_terminal and not binding.publish_wake(probe):
                raise NativeBusy('wake_in_progress')
            self.path.unlink()
        self.sample = None
        self._phase('resident')

    def activate(self, _observation):
        try:
            with self._transition():
                self._activate()
        except NativeBusy:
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
            if binding.uses_pane_terminal:
                self._require_waking_terminal(binding, saved, pid)
            self._confirm_wake(binding, saved)
            return
        if saved['phase'] != 'waking':
            self._confirm_exit(binding, saved)
        else:
            self._restore_failed_wake(binding, saved, pid)
            require(code == '0', 'wake_failed')
        self._save(saved, 'waking')
        if saved.get('terminal_pid') and not dead:
            binding.wake_terminal(saved['checkpoint'])
        else:
            binding.respawn(saved['checkpoint'])
        raise NativeBusy('wake_in_progress')

    def _require_waking_terminal(self, binding, saved, pid):
        try:
            phase = binding.terminal_status()['phase']
        except OSError as exc:
            raise NativeBusy('wake_in_progress') from exc
        if phase in {'parked', 'wake_failed'}:
            checkpoint = saved['checkpoint']
            require(binding.checkpoint(checkpoint) == checkpoint, 'history_changed')
            if phase == 'wake_failed':
                require(binding.terminal_call('repaint')['phase'] == 'parked', 'wake_failed')
            self._save({**saved, 'terminal_pid': pid, 'sleep_pane_pid': pid}, 'hibernated')
            raise Blocked('wake_failed')
        require(phase in {'waking', 'resident'}, 'wake_failed')

    def _restore_failed_wake(self, binding, saved, pid):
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
        raise Blocked('wake_failed')
