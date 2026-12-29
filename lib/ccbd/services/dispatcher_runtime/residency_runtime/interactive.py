"""Residency of an existing pane without changing its execution route."""
from __future__ import annotations

from contextlib import nullcontext
import os
from pathlib import Path
import sys

from agents.models import RuntimeMode
from ccbd import interactive_hibernation
from provider_backends.residency import policy
from provider_core.pathing import session_filename_for_agent
from storage.atomic import atomic_write_json

from ..lifecycle_start_runtime.recovery import dispatch_suspended
from .evaluate import gate_reason, policy_reason
from .models import ResidencyReason
from .workers import Blocked, NativeBusy, WorkerSlot, _read, quiet, require


def auto_policy(dispatcher, name):
    spec = dispatcher._config.agents[name]
    section = getattr(dispatcher._config, 'residency', None)
    env = getattr(spec, 'env', {})
    return (getattr(section, 'default_mode', policy.AUTO) == policy.AUTO
            and policy.ENV_NAME not in env and policy.LEGACY_OMP_ENV_NAME not in env)


def selected(dispatcher, name):
    if sys.platform != 'linux':
        return False
    spec = dispatcher._config.agents[name]
    return getattr(spec, 'provider', '') == 'omp' and (interactive_hibernation.retained(dispatcher._layout, name) or (
        getattr(spec, 'runtime_mode', None) == RuntimeMode.PANE_BACKED and not getattr(spec, 'dispatch_disabled', False)
        and str(getattr(spec, 'role', '')).lower() != 'frontdesk' and name.lower() != 'frontdesk'
        and getattr(spec, 'provider_command_template', None) is None and auto_policy(dispatcher, name)
    ))


_SNAPSHOT_FIELDS = ('runtime_instance_id', 'session_id', 'leaf_id', 'branch_generation', 'activity_epoch')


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
        from provider_backends.omp.interactive_residency import InteractiveOmp

        d, name = self.d, self.name
        rt = d._registry.get(name)
        require(rt and rt.provider == 'omp' and rt.managed_by == 'ccbd' and rt.desired_state == 'mounted'
                and rt.terminal_backend == 'tmux' and rt.binding_source == 'provider-session'
                and rt.project_id == d._layout.project_id and rt.pane_id and rt.tmux_socket_path
                and rt.active_pane_id == rt.pane_id and rt.runtime_ref == 'tmux:' + rt.pane_id, 'runtime_unknown')
        path = d._layout.ccb_dir / session_filename_for_agent('omp', name)
        require(rt.session_file and Path(rt.session_file) == path, 'session_file_conflict')
        return InteractiveOmp(rt, _read(path), d._layout)

    def _identity(self, binding):
        rt = binding.runtime
        return dict(project_id=rt.project_id, agent=self.name, provider=rt.provider, pane=rt.pane_id,
                    socket=rt.tmux_socket_path, launch=binding.launch['ccb_session_id'],
                    cwd=str(binding.cwd), signature=policy.signature(self.d._registry.spec_for(self.name)))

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
            saved = _read(self.path)
        except FileNotFoundError:
            return None
        require(isinstance(saved, dict) and saved.get('binding') == self._identity(binding)
                and saved.get('phase') in ('quiescing', 'hibernated', 'waking'), 'checkpoint_owner_changed')
        return saved

    def _save(self, saved, phase):
        atomic_write_json(self.path, {**saved, 'phase': phase})
        self._phase(phase)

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
            key = (ancestry, *(probe[k] for k in _SNAPSHOT_FIELDS))
            now = self.now()
            if not self.sample or self.sample[0] != key:
                self.sample = key, now
            elif self.panel_mode == policy.AUTO and now >= self.sample[1] + self.idle_s:
                self._sleep(binding, probe, ancestry, self.idle_s)
        except Exception as exc:
            self.sample = None
            self._failure(exc)

    def _failure(self, exc):
        from provider_backends.omp.interactive_residency import NativeConflict

        reason = str(exc) if isinstance(exc, (Blocked, NativeConflict)) else type(exc).__name__.lower()
        state = 'blocked' if interactive_hibernation.retained(self.d._layout, self.name) else 'resident'
        self._phase(state, reason)

    def _idle(self, binding):
        _, dead, _, attached = binding.pane()
        require(not dead, 'pane_conflict')
        probe, ancestry = binding.native('interactive_probe')
        require(probe.get('state') == 'idle', probe.get('reason') or 'native_unknown')
        require(not attached, 'terminal_attached')
        return probe, ancestry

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

        def commit():
            with d._chain_transition_lock:
                self._guard()
                require(self._binding().launch == binding.launch and not self._load(binding), 'generation_changed')
                quiet(d, self.name, d._registry.get(self.name), delay, never_routed=True)
                require(not binding.pane()[3], 'terminal_attached')
                self._save(saved, 'quiescing')

        # A new submission after the intent is saved stays queued behind the claim fence.
        answer = binding.exit(ancestry, commit=commit, **{key: probe[key] for key in _SNAPSHOT_FIELDS})
        if answer.get('state') == 'blocked':
            require(answer.get('runtime_instance_id') == saved['runtime_instance_id'], 'pane_conflict')
            self.path.unlink()
            raise Blocked(answer.get('reason') or 'native_busy')
        require(answer.get('state') == 'exiting', 'sleep_not_confirmed')
        self.sample = None
        self.next_probe = self.now()
        self._confirm_exit(binding, saved)

    def _confirm_exit(self, binding, saved):
        from provider_backends.omp.interactive_residency import exited

        _, dead, code, _ = binding.pane()
        if not dead or not exited(saved['ancestry']):
            raise NativeBusy('sleep_in_progress')
        require(code == '0' and binding.checkpoint(saved['checkpoint']) == saved['checkpoint'], 'sleep_not_confirmed')
        if saved['phase'] != 'hibernated':
            self._save(saved, 'hibernated')
        else:
            self._phase('hibernated')

    def _observe_saved(self, binding, saved):
        try:
            if saved['phase'] == 'waking':
                self._confirm_wake(binding, saved)
            else:
                self._confirm_exit(binding, saved)
        except NativeBusy:
            self._phase(saved['phase'])

    def _confirm_wake(self, binding, saved):
        try:
            probe, _ = binding.native('interactive_probe')
        except OSError as exc:
            raise NativeBusy('wake_in_progress') from exc
        require(probe.get('runtime_instance_id') and probe['runtime_instance_id'] != saved['runtime_instance_id'],
                'unexpected_instance')
        before = saved['checkpoint']
        after = binding.checkpoint(probe)
        require({**after, 'leaf_id': before['leaf_id']} == before, 'resume_mismatch')
        require(probe.get('ingress_ready') is True or probe.get('reason') == 'editor_draft', 'native_not_ready')
        with self.d._chain_transition_lock:
            self._guard()
            refreshed = self.d._runtime_service.refresh_provider_binding(self.name, recover=False)
            require(refreshed and refreshed.pane_state == 'alive' and refreshed.pane_id == binding.runtime.pane_id,
                    'runtime_unknown')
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
            self._confirm_wake(binding, saved)
            return
        if saved['phase'] != 'waking':
            self._confirm_exit(binding, saved)
        else:
            require(pid == saved['ancestry'][-1][0] and code == '0', 'wake_failed')
        self._save(saved, 'waking')
        binding.respawn(saved['checkpoint'])
        raise NativeBusy('wake_in_progress')
