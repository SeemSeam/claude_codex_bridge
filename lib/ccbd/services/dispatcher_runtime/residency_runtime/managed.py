"""Residency of a non-OMP agent run by the worker supervisor (``CCB_RESIDENCY=auto|ondemand``).

The supervisor is the tmux pane's own process and owns the provider's stdio
child. A mailbox child takes no interactive input, so work reaches such an agent
only through a claim made here; a native terminal child (an opted-in Pi) also
takes the user's own typing at the pane, which nothing here dispatches and the
idle window counts as activity. This is the daemon side: it binds the registry
entry, the session sidecar, the daemon lease and the tmux pane to that one
process, wakes it only for real demand, and keeps the agent's hibernation record
in step with the checkpoint the supervisor holds.
"""
from __future__ import annotations
from dataclasses import replace

import os
from pathlib import Path
import socket
import time

from agents.models import AgentState
from ccbd.api_models import TargetKind

from .demand import scan_demand
from .evaluate import gate_reason, policy_reason
from .models import HEAD_REPLY, HEAD_REQUEST, ResidencyReason
from .workers import Blocked, NativeBusy, WorkerSlot, _pane_pid, _read, _same_binding, quiet, require
from ..lifecycle_start_runtime.recovery_runtime.slots import dispatch_suspended

MODES = frozenset({'auto', 'ondemand'})
# Session sidecar keys that only a supervisor launch writes.
WORKER_KEYS = ('ccb_worker_socket', 'ccb_worker_signature', 'ccb_worker_mode')
GUARD_NAME = 'residency-guard.json'
PHASES = frozenset({'cold', 'waking', 'resident', 'hibernated', 'blocked'})
# Phases of a supervisor that has no provider child.
CHILDLESS = frozenset({'cold', 'waking', 'hibernated', 'blocked'})
# A resident that is merely busy settles by itself: it is observed again later
# and is never counted as a failed launch.
BUSY = frozenset({
    'native_busy', 'native_tool', 'background_work', 'model_busy',
    'starting', 'recent_activity', 'transcript_writing', 'control_pending', 'background_pending',
    'task_running', 'task_in_flight', 'turn_active',
    'tool_running', 'tool_pending', 'streaming', 'compacting', 'pending_messages', 'auto_retry', 'history_unstable',
})
CALL_TIMEOUT_S = 5.0
SLEEP_TIMEOUT_S = 45.0
# One attempt waits this long for the child a wake is opening. A wake that is
# still opening after the limit is a failed launch, not a slow one.
OPEN_WAIT_S = 30.0
OPEN_LIMIT_S = 180.0
OPEN_POLL_S = 0.2


def _policy():
    from provider_backends.residency import policy
    return policy


def _text(value) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def supported(provider: str) -> bool:
    """Whether a residency supervisor can run this provider at all."""
    try:
        return bool(provider) and provider != 'omp' and bool(_policy().supported(provider))
    except Exception:
        return False


def selected(dispatcher, name) -> bool:
    """The policy hands this agent's residency to a worker supervisor.

    An explicit ``always``, an unsupported provider and a policy that cannot be
    read (an invalid mode is a launch-time config error) all select nothing.
    """
    spec = getattr(getattr(dispatcher, '_config', None), 'agents', {}).get(name)
    provider = getattr(spec, 'provider', '')
    if not provider or provider == 'omp':
        return False
    try:
        policy = _policy()
        return bool(policy.supported(provider)) and policy.mode(spec) in MODES
    except Exception:
        return False


def retained(dispatcher, name) -> bool:
    """The agent has no slot, but its instance still belongs to a worker.

    Such a pane is a non-interactive supervisor: a prompt typed into it is
    lost. A hibernation record blocks the same way: only the daemon adoption
    transaction may move it to a new owner, and nothing here proves that a
    replacement launch owns the history it names.
    """
    spec = getattr(getattr(dispatcher, '_config', None), 'agents', {}).get(name)
    provider = getattr(spec, 'provider', '')
    if not supported(provider):
        return False
    from provider_core.pathing import session_filename_for_agent
    layout = dispatcher._layout
    try:
        sidecar = _read(layout.ccb_dir / session_filename_for_agent(provider, name))
    except FileNotFoundError:
        sidecar = None
    except (OSError, ValueError):
        return True
    if sidecar is not None and (not isinstance(sidecar, dict) or any(key in sidecar for key in WORKER_KEYS)):
        return True
    try:
        _read(layout.agent_dir(name) / 'hibernation.json')
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return True


def status_of(b, response):
    """Validate one supervisor answer and tie its child to the supervisor; an unknown shape never passes."""
    from provider_backends.residency import transport
    require(isinstance(response, dict) and response.get('phase') in PHASES, 'control_unknown')
    phase, child, born = response['phase'], response.get('child'), response.get('born')
    probe, checkpoint = response.get('probe'), response.get('checkpoint')
    require(isinstance(probe, dict) and type(probe.get('idle')) is bool and isinstance(probe.get('reason'), str)
            and isinstance(probe.get('session_id'), str) and isinstance(probe.get('revision'), str)
            and isinstance(probe.get('runtime_instance_id'), str)
            and (checkpoint is None or isinstance(checkpoint, dict)), 'control_unknown')
    require(_interactive(b, probe), 'control_unknown')
    if child is None:
        require(born is None and phase in CHILDLESS and probe['pid'] is None and probe['reason'] == phase,
                'child_unknown')
    else:
        # A session whose history is not durable yet (Codex) may report no revision.
        require(type(child) is int and child > 0 and type(born) is int and born > 0
                and phase in ('waking', 'resident') and probe['pid'] == child and probe['runtime_instance_id']
                and probe['session_id'] and (probe['revision'] or checkpoint is None), 'child_unknown')
        # The real child: a direct child of the supervisor, with the start time the supervisor reported.
        require(transport.process(child) == (b.pid, born), 'child_conflict')
    return response


def _interactive(b, probe) -> bool:
    """Only a native Pi probe can supply an input generation and editor state."""
    if 'interactive' not in probe:
        return 'activity' not in probe and 'editor_busy' not in probe
    return (b.provider == 'pi' and probe['interactive'] is True
            and type(probe.get('activity')) is int and probe['activity'] >= 0
            and type(probe.get('editor_busy')) is bool)


def native_key(status):
    """Identity of a verified idle resident; anything else is refused with its own reason.

    The activity generation of a native terminal child is part of that identity: a keystroke or a
    finished turn the user made at the pane, which nothing here dispatched, is a new idle sample.
    """
    p = status['probe']
    require(p['idle'] is True, p['reason'] or 'native_unknown')
    return (status['born'], p['pid'], p['runtime_instance_id'], p['session_id'], p['revision'], p.get('activity'))


class Binding:
    """One supervisor instance: the agent's tmux pane process, its provider child and the daemon lease."""

    def __init__(self, d, name):
        from provider_backends.residency import transport
        from provider_core.pathing import session_filename_for_agent
        self.d, self.name = d, name
        self.layout = layout = d._layout
        self.rt = rt = d._registry.get(name)
        spec = d._registry.spec_for(name)
        self.provider = provider = getattr(spec, 'provider', '')
        policy = _policy()
        require(selected(d, name) and rt and rt.provider == provider and rt.managed_by == 'ccbd'
                and rt.desired_state == 'mounted' and rt.state == AgentState.IDLE and rt.terminal_backend == 'tmux'
                and rt.binding_source == 'provider-session' and rt.pane_state == 'alive'
                and rt.project_id == layout.project_id and rt.pane_id and rt.tmux_socket_path
                and rt.runtime_ref == 'tmux:' + rt.pane_id and rt.active_pane_id == rt.pane_id
                and rt.health in ('healthy', 'restored') and rt.binding_generation == rt.runtime_generation
                and rt.binding_generation > 0, 'runtime_unknown')
        self.session = layout.ccb_dir / session_filename_for_agent(provider, name)
        require(rt.session_file and Path(rt.session_file) == self.session, 'session_file_conflict')
        data = _read(self.session)
        self.state_dir = layout.agent_provider_state_dir(name, provider)
        self.digest, self.mode = policy.signature(spec), policy.mode(spec)
        self.launch = data.get('ccb_session_id')
        self.socket = data.get('ccb_worker_socket')
        self.cwd = Path(data['work_dir']).resolve(strict=True) if _text(data.get('work_dir')) else None
        require(data.get('ccb_worker_signature') == self.digest and self.mode in MODES
                and data.get('ccb_worker_mode') == self.mode and _text(self.socket)
                and Path(self.socket).is_absolute() and str(Path(self.socket)) == self.socket
                and data.get('active') is not False and data.get('agent_name') == name
                # Every worker launch record names its provider; another one is not this agent's.
                and data.get('provider') == provider and data.get('ccb_project_id') == rt.project_id
                and _text(self.launch) and data.get('pane_id') == rt.pane_id
                and data.get('tmux_socket_path') == rt.tmux_socket_path
                and data.get('runtime_dir') == str(layout.agent_provider_runtime_dir(name, provider))
                and data.get('workspace_path') == rt.workspace_path and _text(data.get('start_dir'))
                and self.cwd is not None
                and Path(data['start_dir']).resolve(strict=True) == layout.ccb_dir.parent.resolve(strict=True)
                and self.cwd in (Path(rt.workspace_path).resolve(strict=True),
                                 layout.ccb_dir.parent.resolve(strict=True)),
                'session_conflict')
        self.pid = _pane_pid(rt, self.launch)
        # PID owner: the pane process belongs to this user and runs in the agent's work directory.
        require(Path(f'/proc/{self.pid}').stat().st_uid == os.getuid(), 'owner_conflict')
        self.born = transport.process(self.pid)[1]
        require(rt.runtime_pid in (None, self.pid)
                and Path(f'/proc/{self.pid}/cwd').resolve(strict=True) == self.cwd, 'worker_conflict')
        self.lease = _read(layout.ccbd_lease_path)
        require(self.lease['ccbd_pid'] == os.getpid() and self.lease['mount_state'] == 'mounted'
                and self.lease['project_id'] == rt.project_id and type(self.lease.get('generation')) is int
                and rt.daemon_generation == self.lease['generation'], 'lease_conflict')
        self.identity = dict(project_id=rt.project_id, actor=name, launch=self.launch, cwd=str(self.cwd),
                             daemon=rt.daemon_generation, signature=self.digest, owner=self.pid, born_at=self.born,
                             pane=rt.pane_id, binding=rt.binding_generation, runtime=rt.runtime_generation,
                             socket=rt.tmux_socket_path)

    def bound(self) -> bool:
        """The supervisor's persisted record names a native session, so a cold open would not be fresh."""
        try:
            guard = _read(self.state_dir / GUARD_NAME)
        except FileNotFoundError:
            return False
        return (not isinstance(guard, dict) or guard.get('session_id') is not None
                or guard.get('checkpoint') is not None)

    def call(self, op, *, commit=None, **fields):
        from provider_backends.residency import transport
        request = dict(operation=op, signature=self.digest, actor=self.name, launch=self.launch, cwd=str(self.cwd),
                       generation=self.lease['generation'], project_id=self.rt.project_id, **fields)
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(SLEEP_TIMEOUT_S if op == 'sleep' else CALL_TIMEOUT_S)
            conn.connect(self.socket)
            # The peer is the pane process itself, still the one bound above.
            require(transport.peer(conn) == self.pid and transport.process(self.pid)[1] == self.born,
                    'owner_conflict')
            if commit:
                require(_pane_pid(self.rt, self.launch) == self.pid, 'pane_changed')
                with self.d._chain_transition_lock:
                    commit()
                    transport.send(conn, request)
            else:
                transport.send(conn, request)
            response = transport.receive(conn)
        if 'error' in response:
            raise transport.Refused(str(response['error']))
        return response


class ManagedSlot(WorkerSlot):
    """Daemon side of one supervised agent.

    It shares the OMP slot's hibernation record, claim check and idle sampling.
    The checkpoint the supervisor holds, not the record, is what a wake or a
    publish names; the record only has to agree with it.
    """
    waking_interval = 2

    def __init__(self, coordinator, name):
        super().__init__(coordinator, name)
        self.opening_since = None
        self.resident = None

    def guard(self, b=None, *, claimed=False):
        d, name = self.d, self.name
        require(not self.owner._closed and not gate_reason(d, name) and not policy_reason(d, name)
                and not dispatch_suspended(d), 'dispatch_blocked')
        if b:
            policy = _policy()
            rt = d._registry.get(name)
            spec = d._registry.spec_for(name)
            # The dispatcher's own claim moves an idle runtime to BUSY and ends
            # its idle interval. That is the only change a post-claim check
            # tolerates; every other difference is a new binding.
            same = _same_binding(rt, b.rt) or (claimed and rt is not None and rt.state is AgentState.BUSY
                                               and _same_binding(replace(rt, state=b.rt.state), b.rt))
            require(selected(d, name) and same and (claimed or rt.dispatch_idle_since == b.rt.dispatch_idle_since)
                    and policy.signature(spec) == b.digest and policy.mode(spec) == b.mode, 'generation_changed')
            lease = _read(d._layout.ccbd_lease_path)
            require(all(lease.get(k) == b.lease.get(k)
                        for k in ('generation', 'daemon_instance_id', 'ccbd_pid', 'mount_state')), 'lease_changed')

    def due(self, now):
        # Cold, blocked and hibernated supervisors change only through a wake this slot issues.
        return now >= self.next_probe and self.summary['residency_state'] not in ('hibernated', 'cold', 'blocked')

    def control(self, job_id=None):
        """Address and identity of the resident that may run a job now; None in every other state.

        Before the claim the job this slot was activated for is still queued,
        which is exactly what :meth:`can_claim` admits. After the claim the
        dispatcher has marked it active: the resident verified at activation is
        then rechecked against the BUSY runtime, the active job and the live
        processes. That check does not depend on the expiring pre-claim grant,
        which an observation of the busy agent clears. A ``job_id`` narrows the
        result to that exact job.
        """
        ready = self.ready
        if ready and (job_id is None or job_id == ready[1]) and self.can_claim(ready[1]):
            return self._address(ready[0], ready[2], ready[3], self.resident[4] if self.resident else None)
        resident = self.resident
        if resident is None or (job_id is not None and job_id != resident[1]):
            return None
        b, claimed, child, born, probe = resident
        return self._address(b, child, born, probe) if self._holds(b, claimed, child, born) else None

    @staticmethod
    def _address(b, child, born, probe):
        if probe is None:
            return None
        return dict(socket=str(b.socket), actor=b.name, launch=b.launch, cwd=str(b.cwd),
                    generation=b.lease['generation'], project_id=b.rt.project_id, signature=b.digest,
                    supervisor=b.pid, supervisor_born=b.born, child=child, born=born,
                    session_id=probe['session_id'], runtime_instance_id=probe['runtime_instance_id'])

    def _holds(self, b, claimed, child, born) -> bool:
        """Post-claim: the activated job is this agent's active job and the verified resident is unchanged."""
        from provider_backends.omp.worker import process
        try:
            self.guard(b, claimed=True)
            return (bool(claimed) and self.d._state.active_job_for(TargetKind.AGENT, self.name) == claimed
                    and process(b.pid)[1] == b.born and process(child) == (b.pid, born))
        except (Blocked, OSError, IndexError, KeyError, ValueError):
            return False

    @staticmethod
    def _confirm_history(status, cp):
        # The supervisor holds the exact native checkpoint; the record only has to name the same history.
        current = status['checkpoint']
        require(isinstance(cp, dict) and isinstance(current, dict) and current['session_id'] == cp['session_id']
                and current['revision'] == cp['revision'] and status['probe']['session_id'] == cp['session_id'],
                'resume_mismatch')

    def _agreed(self, saved, status):
        """The checkpoint a transition names: the supervisor's, which must be the record's history."""
        cp = status['checkpoint']
        require(saved is None or cp is not None, 'checkpoint_conflict')
        if saved is not None:
            self._confirm_history(status, saved['checkpoint'])
        return cp

    @staticmethod
    def _confirm_resident(saved, b, status):
        # The same instance can only be the survivor of a rejected exit. Another
        # instance is a completed restore, whether this daemon or a relaunched
        # supervisor (auto mode) performed it.
        p = status['probe']
        if saved['previous'] is not None and p['runtime_instance_id'] == saved['previous']:
            require(saved['phase'] == 'quiescing' and p['session_id'] == saved['checkpoint']['session_id'],
                    'stale_instance')
        else:
            require(saved['phase'] in ('waking', 'hibernated'), 'unexpected_instance')
            ManagedSlot._confirm_history(status, saved['checkpoint'])

    @staticmethod
    def _ready(status, fresh) -> bool:
        """True when the resident may take work; NativeBusy when it is merely busy."""
        probe = status['probe']
        if probe.get('editor_busy') is True:
            # An unsent draft holds the native editor and a prompt over it is refused natively: the
            # queued head waits for it as for any busy resident, and nothing is claimed.
            raise NativeBusy('draft_pending')
        if probe['idle'] is True:
            return True
        if probe['reason'] in BUSY:
            raise NativeBusy(probe['reason'])
        # Only a session without durable history may take its first task on the supervisor's ingress proof.
        return fresh and probe.get('ingress_ready') is True

    def observe(self, obs):
        self.ready = None
        if obs.reason != ResidencyReason.IDLE or obs.pending_count or obs.summary_drift:
            # As for the OMP pane: demand seen on a due probe is judged again at the configured
            # interval, not on the very next heartbeat.
            self.sample = None
            self.next_probe = self.now() + self.probe_interval
            return
        try:
            self.guard()
            b = Binding(self.d, self.name)
            saved = self._load(b)
            status = status_of(b, b.call('status'))
            if self.resident is not None and (status['child'], status['born']) != (self.resident[2], self.resident[3]):
                # The verified resident is gone or was replaced; nothing may address it any more.
                self.resident = None
            phase = status['phase']
            if status['child'] is None:
                # Nothing to settle without a child. A wake still opening is looked at again soon.
                self.sample = None
                self._phase(phase, status.get('detail') or None)
                self.next_probe = self.now() + (self.waking_interval if phase == 'waking' else self.probe_interval)
                return
            if phase == 'waking':
                # Demand disappeared after a wake. Finish only the restore already
                # under way, without issuing a claim or another wake.
                self.next_probe = self.now() + self.waking_interval
                self._settle(b, saved, status)
                return
            require(phase == 'resident', 'transition_unconfirmed')
            self._phase('resident')
            # An unsent draft in the native editor is not slept over; once it is gone, the window starts afresh.
            require(status['probe'].get('editor_busy') is not True, 'draft_pending')
            key = native_key(status), b.rt.dispatch_idle_since, b.identity
            if saved:
                self._confirm_resident(saved, b, status)
                with self.d._chain_transition_lock:
                    self.guard(b)
                    self.path.unlink()
            now = self.now()
            if not self.sample or self.sample[0] != key:
                self.sample = key, now
                return
            if now < self.sample[1] + self.idle_s:
                return
            # A direct Pi turn creates no mailbox. As on manual sleep, allow a missing
            # summary only if the inbound history is empty, including at commit.
            self._hibernate(b, status, self.idle_s, never_routed=status['probe'].get('interactive') is True)
        except Exception as exc:
            self.sample = None
            reason = str(exc) if isinstance(exc, Blocked) else type(exc).__name__
            self._phase('resident' if self.summary['residency_state'] == 'resident' else 'unknown', reason)

    def _forget_instance(self):
        super()._forget_instance()
        self.resident = None

    def _at_rest(self, b, delay, never_routed=False):
        # The same check through this module's name, where this slot's callers and tests patch it.
        if never_routed:
            quiet(self.d, self.name, b.rt, delay, never_routed=True)
        else:
            quiet(self.d, self.name, b.rt, delay)

    def _prepare_exit(self, b, status, delay, never_routed=False):
        # A session without durable history is never hibernated; that gate comes first.
        cp = status['checkpoint']
        require(isinstance(cp, dict) and cp['session_id'] == status['probe']['session_id']
                and cp['revision'] == status['probe']['revision'], 'not_checkpointable')
        self._at_rest(b, delay, never_routed)
        return cp, status['probe']['runtime_instance_id']

    def _confirm_slept(self, b, cp, result):
        require(status_of(b, result)['phase'] == 'hibernated' and result['checkpoint'] == cp, 'sleep_not_confirmed')

    def _sleep(self):
        self.guard()
        b = Binding(self.d, self.name)
        saved = self._load(b)
        status = status_of(b, b.call('status'))
        phase = status['phase']
        if status['child'] is None:
            # Nothing is open. A blocked supervisor is not asleep, and a wake under way is not undone.
            require(phase in ('cold', 'hibernated'), 'worker_blocked' if phase == 'blocked' else 'transition_unconfirmed')
            self._forget_instance()
            self._phase(phase, status.get('detail') or None)
            return
        require(phase == 'resident', 'transition_unconfirmed')
        self._phase('resident')
        require(status['probe'].get('editor_busy') is not True, 'draft_pending')
        if saved:
            self._confirm_resident(saved, b, status)
            with self.d._chain_transition_lock:
                self.guard(b)
                self.path.unlink()
        self._hibernate(b, status, 0, never_routed=True)

    def _settle(self, b, saved, status):
        cp = self._agreed(saved, status)
        if cp is None:
            require(status['probe']['idle'] is True or status['probe'].get('ingress_ready') is True, 'native_unknown')
        else:
            # A restored session is published only once it is idle.
            native_key(status)
            if saved:
                require(saved['phase'] == 'waking', 'unexpected_instance')

        def settle():
            self.guard(b)
            quiet(self.d, self.name, b.rt, 0)

        b.call('publish', checkpoint=cp, pid=status['child'], commit=settle)
        with self.d._chain_transition_lock:
            settle()
            if saved:
                self.path.unlink()
        self._phase('resident')

    def _reconciled(self, b, saved, status):
        """A refused exit can be followed by a local turn and Pi's own exit before the next observation.

        Only an unconfirmed intent may yield to the authenticated supervisor's final history. Confirm
        even an unchanged checkpoint so a newly restored instance is not mistaken for the survivor.
        """
        if status['phase'] != 'hibernated' or saved['phase'] != 'quiescing' or b.provider != 'pi':
            return saved
        cp, old, probe = status['checkpoint'], saved['checkpoint'], status['probe']
        require(isinstance(cp, dict) and _text(cp.get('session_id')) and _text(cp.get('revision'))
                and probe['session_id'] == cp['session_id'] == old['session_id']
                and probe['revision'] == cp['revision'] and cp.get('session_path') == old.get('session_path'),
                'resume_mismatch')
        with self.d._chain_transition_lock:
            self.guard(b)
            require(self._load(b) == saved, 'checkpoint_owner_changed')
            saved = dict(saved, phase='hibernated', checkpoint=cp)
            self._save(b, 'hibernated', cp, saved['previous'])
        return saved

    def _await_open(self, b):
        """Wait for the child a wake is opening; a wake that ended without one is a failed launch."""
        if self.opening_since is None:
            self.opening_since = self.now()
        deadline = self.now() + OPEN_WAIT_S
        while True:
            self.guard()
            status = None
            try:
                status = status_of(b, b.call('status'))
            except ConnectionError:
                pass  # The child is being replaced; only a later answer counts.
            if status is not None and status['child'] is not None:
                self.opening_since = None
                return status
            if status is not None and status['phase'] != 'waking':
                self.opening_since = None
                raise Blocked('wake_failed')
            if self.now() - self.opening_since >= OPEN_LIMIT_S:
                self.opening_since = None
                raise Blocked('wake_stalled')
            if self.now() >= deadline:
                raise NativeBusy('native_not_ready')
            time.sleep(OPEN_POLL_S)

    def _activate(self, obs=None, *, restore_only=False):
        """Wake the supervisor for a demand head, or for ``None``: a wake no demand asked for.

        Both run the same protected restore. Without a head the gate is fresh and the
        dispatcher and ledgers are rechecked at rest before anything is sent, and the
        instance ends resident with no claim: the next real head claims it.

        ``restore_only`` is the foreground open's: a cold supervisor may then open only the
        session whose checkpoint it or the record holds, never a fresh one, which nothing
        could put back to sleep.
        """
        self.guard()
        b = Binding(self.d, self.name)
        saved = self._load(b)
        status = status_of(b, b.call('status'))

        def commit():
            # The exact mailbox head is rechecked under the dispatcher lock before
            # anything is sent to the supervisor.
            self.guard(b)
            if obs is None:
                quiet(self.d, self.name, b.rt, 0, never_routed=True)
                return
            scan = scan_demand(self.d, self.name)
            require(scan.head and scan.head.kind in (HEAD_REQUEST, HEAD_REPLY) and not scan.active_job_id
                    and scan.head.fingerprint == obs.head.fingerprint and scan.head.reason == obs.head.reason,
                    'head_changed')

        phase = status['phase']
        if saved is not None and status['child'] is None:
            saved = self._reconciled(b, saved, status)
        cp = self._agreed(saved, status) if saved is not None and status['child'] is not None else status['checkpoint']
        if phase in ('hibernated', 'cold'):
            # The supervisor holds the exact checkpoint; a missing daemon record never means fresh.
            cp = saved['checkpoint'] if saved is not None else cp
            if cp is None:
                require(phase == 'cold' and not b.bound(), 'history_without_checkpoint')
                require(not restore_only, 'never_opened')
            old = saved['previous'] if saved is not None else None

            def wake_commit():
                commit()
                if cp is not None:
                    self._save(b, 'waking', cp, old)

            status = status_of(b, b.call('wake', checkpoint=cp, commit=wake_commit))
            require(status['phase'] == 'waking', 'wake_not_confirmed')
            self.opening_since = self.now()
            status = self._await_open(b)
            cp = self._agreed(saved, status)
        elif phase == 'waking':
            # A wake an earlier attempt started is only waited for, never repeated.
            status = self._await_open(b)
            cp = self._agreed(saved, status)
        else:
            require(phase == 'resident', 'worker_blocked' if phase == 'blocked' else 'transition_unconfirmed')
            if obs is None:
                # Already awake: a record a wake left behind is settled; nothing is published or claimed.
                if saved is not None:
                    self._confirm_resident(saved, b, status)
                with self.d._chain_transition_lock:
                    commit()
                    if cp is not None:
                        self.path.unlink(missing_ok=True)
                self._phase('resident')
                return

        fresh = cp is None
        require(self._ready(status, fresh), status['probe']['reason'] or 'native_unknown')
        if status['phase'] == 'waking':
            # Only an instance that may take work becomes the agent's resident.
            b.call('publish', checkpoint=status['checkpoint'], pid=status['child'], commit=commit)
            status = status_of(b, b.call('status'))
        require(status['phase'] == 'resident', 'unconfirmed_transition')
        if saved is not None:
            self._confirm_resident(saved, b, status)
        elif not fresh:
            self._confirm_history(status, cp)
        with self.d._chain_transition_lock:
            commit()
            if cp is not None:
                self.path.unlink(missing_ok=True)
        # Publishing opens the keyboard: the buffered first keystrokes may already
        # be a draft. That blocks a claim, not the manual wake which delivered them.
        if obs is not None or status['probe'].get('editor_busy') is not True:
            require(self._ready(status, fresh), status['probe']['reason'] or 'native_unknown')
        self._phase('resident')
        if obs is not None:
            self.resident = b, obs.head.job_id, status['child'], status['born'], status['probe']
            self.ready = b, obs.head.job_id, status['child'], status['born'], self.now() + 15


__all__ = ['Binding', 'ManagedSlot', 'native_key', 'retained', 'selected', 'status_of', 'supported']
