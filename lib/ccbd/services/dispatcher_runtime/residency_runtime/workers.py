"""Mailbox-driven residency for explicitly dedicated Linux OMP panes only.

``CCB_RESIDENCY=auto`` (or the M5 ``CCB_OMP_WORKER=1``) keeps the native child
resident until it may hibernate. ``ondemand`` starts the pane with no child at
all: the first queued task alone opens the native session, exactly the one the
launch bound or, when no history is bound, a fresh one.

The project's implicit ``auto`` starts an Agent no launch ever used the same
childless way (``omp_worker_cold`` in its sidecar; the mode stays ``auto``).
That pane opens a fresh session only while its own launch still proves nothing
was ever used; any other record keeps the queue pending, as ``ondemand`` keeps
a session that cannot be restored.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import subprocess
import time

from agents.models import AgentState
from ccbd.api_models import TargetKind
from storage.atomic import atomic_write_json
from storage.locks import file_lock
from ..lifecycle_start_runtime.recovery_runtime.slots import dispatch_suspended
from .demand import resolve_stores, scan_demand
from .evaluate import gate_reason, policy_reason
from .models import ResidencyReason, HEAD_REQUEST, HEAD_REPLY


class Blocked(RuntimeError):
    pass


class NativeBusy(Blocked):
    """A verified resident is still processing a turn, not a failed start."""


# The only phases a daemon checkpoint record may carry; anything else is not a record
# a transition may rely on.
CHECKPOINT_PHASES = frozenset({'quiescing', 'hibernated', 'waking'})


def checkpoint_guard_path(path: Path) -> Path:
    """The stable per-record lock path every checkpoint writer serializes behind.

    A read followed by an atomic replace is not a compare-and-swap: the move
    transaction's rebind, the worker's final save, adoption and the lifecycle
    record drops all take this same file lock around their read-modify-write,
    so a concurrent writer is refused instead of being overwritten.
    """
    return path.parent / (path.name + '.lock')


def require(condition, reason):
    if not condition:
        raise Blocked(reason)


def _same_binding(a, b):
    return a is not None and all(getattr(a, key) == getattr(b, key) for key in (
        'state', 'health', 'desired_state', 'managed_by', 'provider', 'terminal_backend', 'tmux_socket_path',
        'pane_id', 'active_pane_id', 'pane_state', 'pid', 'runtime_pid', 'started_at', 'session_file', 'session_id',
        'session_ref', 'runtime_ref', 'project_id', 'workspace_path', 'binding_generation', 'runtime_generation',
        'daemon_generation', 'binding_source', 'runtime_root', 'tmux_socket_name', 'tmux_window_id', 'tmux_window_name'))


def adopt_checkpoint(layout, before, after):
    """Only the daemon adoption transaction may advance a retained pane's epoch.

    No change to owner, launch, configuration or history is authorized here.
    Binding and the supervisor check those independently before any transition.
    """
    # updated_runtime timestamps each authority epoch, not the OS process.
    # Keep the supervisor PID and kernel start time in identity unchanged.
    epoch = before.binding_generation
    if (not before.daemon_generation or not after.daemon_generation
            or after.daemon_generation <= before.daemon_generation
            or before.runtime_generation != epoch or after.binding_generation != epoch + 1
            or after.runtime_generation != epoch + 1 or before.binding_source != 'provider-session'
            or not _same_binding(before, replace(after, daemon_generation=before.daemon_generation,
                                                 started_at=before.started_at, binding_generation=epoch,
                                                 runtime_generation=epoch))):
        return
    path = layout.agent_dir(before.agent_name) / 'hibernation.json'
    # One shared guard with the move rebind and the worker saves: the record is
    # re-read and compared inside the lock, so a concurrent rewrite is seen
    # as-is instead of being replaced from a stale read.
    with file_lock(checkpoint_guard_path(path)):
        try:
            record = _read(path)
            identity = record['binding']
            if (identity['actor'] == before.agent_name and identity['project_id'] == before.project_id
                    and identity['binding'] == identity['runtime'] == epoch
                    and identity['daemon'] == before.daemon_generation and identity['pane'] == before.pane_id
                    and identity['socket'] == before.tmux_socket_path):
                identity.update(daemon=after.daemon_generation, binding=epoch + 1, runtime=epoch + 1)
                atomic_write_json(path, record)
        except (Blocked, KeyError, OSError, ValueError, TypeError):
            # A missing, corrupt or unwritable checkpoint cannot authorize a wake.
            return


def selected(dispatcher, name):
    """The policy hands this OMP agent's residency to its dedicated pane worker.

    ``CCB_RESIDENCY=auto|ondemand`` and the M5 ``CCB_OMP_WORKER=1`` (auto)
    select it. An invalid mode is a launch-time config error and selects nothing.
    """
    from provider_backends.residency import policy
    spec = getattr(getattr(dispatcher, '_config', None), 'agents', {}).get(name)
    if getattr(spec, 'provider', '') != 'omp':
        return False
    try:
        return policy.mode(spec) in policy.WORKER_MODES
    except Exception:
        return False


def retained(dispatcher, name):
    """The agent has no slot, but its pane is still a worker launch that started without a child.

    An ``ondemand`` launch, and the implicit ``auto`` of a never-used Agent, may
    hold no native process at all, so once the policy moved away from it
    without a relaunch nothing may claim it as an ordinary pane.
    """
    from provider_core.pathing import session_filename_for_agent
    spec = getattr(getattr(dispatcher, '_config', None), 'agents', {}).get(name)
    if getattr(spec, 'provider', '') != 'omp':
        return False
    try:
        sidecar = _read(dispatcher._layout.ccb_dir / session_filename_for_agent('omp', name))
    except (Blocked, OSError, ValueError, TypeError):
        return False
    return isinstance(sidecar, dict) and (sidecar.get('omp_worker_mode') == 'ondemand'
                                          or sidecar.get('omp_worker_cold') is True)


def quiet(d, name, runtime, delay, *, never_routed=False):
    """The dispatcher and every ledger at rest for one agent.

    ``never_routed`` serves an agent that was never routed anything and so has no
    mailbox summary: the summary must be truly absent, not unreadable, and the
    inbound history must hold no event at all. Every other check stands, so the
    ledgers themselves prove the agent owes nothing. Manual exits and the automatic
    exit of an interactive Pi child may ask for this; mailbox workers still require a summary on idle.
    """
    require(runtime.state == AgentState.IDLE and runtime.queue_depth == 0 and runtime.dispatch_idle_since
            and not d._state.has_outstanding(name) and not d._reply_projection_pending, 'dispatch_busy')
    elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(runtime.dispatch_idle_since)
    require(elapsed.total_seconds() >= delay, 'dispatch_cooldown')
    for filename in ('pending-admission.json', 'pending-terminal.json'):
        try:
            (d._layout.ccbd_dir / filename).lstat()
        except FileNotFoundError:
            continue
        raise Blocked('transaction_pending')
    service = d._execution_service
    for attr in ('_starting', '_polling', '_active', '_pending_replays'):
        for job_id in tuple(getattr(service, attr)):
            job = d.get(job_id)
            require(job is not None and job.agent_name != name, 'execution_pending')
    stores = resolve_stores(d)
    require(all(v is not None for v in vars(stores).values()), 'ledger_unavailable')
    summary = stores.mailbox.load(name)
    if summary is None and never_routed:
        require(not d._layout.agent_mailbox_path(name).exists(), 'mailbox_pending')
        require(not stores.inbound.list_agent(name), 'ledger_pending')
    else:
        require(summary is not None and not (summary.queue_depth or summary.pending_reply_count
                or summary.active_inbound_event_id or summary.head_inbound_event_id), 'mailbox_pending')
    for edge in d._message_bureau.pending_callback_edges():
        require(name not in (edge.parent_agent, edge.callback_target_agent, edge.original_caller), 'callback_pending')
    scan = scan_demand(d, name, stores)
    require(not (scan.head or scan.pending_count or scan.summary_drift or scan.active_job_id), 'ledger_pending')


def native_key(status):
    p = status['probe']
    require(p.get('residency_version') == 1 and p.get('pid') == status['child']
            and p.get('runtime_instance_id') and p.get('session_id'), 'native_unknown')
    require(p.get('state') == 'idle', p.get('reason') or 'native_unknown')
    require(p.get('leaf_id') and p.get('session_path') and type(p.get('activity_epoch')) is int
            and p['activity_epoch'] >= 0 and type(p.get('branch_generation')) is int
            and p['branch_generation'] >= 0, 'native_unknown')
    return (status['born'], p['pid'], p['runtime_instance_id'], p['activity_epoch'],
            p['session_path'], p['session_id'], p['leaf_id'], p['branch_generation'])


def _read(path):
    require(not path.is_symlink(), 'binding_symlink')
    return json.loads(path.read_bytes())


def _pane_pid(rt, launch):
    fmt = '#{pane_pid}|#{pane_dead}|#{pane_id}|#{@ccb_agent}|#{@ccb_project_id}|#{@ccb_session_id}|#{@ccb_managed_by}'
    result = subprocess.run(['tmux', '-S', rt.tmux_socket_path, 'display-message', '-p', '-t', rt.pane_id, fmt],
                            timeout=2, capture_output=True, text=True, check=True)
    pid, *fields = result.stdout.strip().split('|')
    require(fields == ['0', rt.pane_id, rt.agent_name, rt.project_id, launch, 'ccbd'], 'pane_conflict')
    return int(pid)


def _childless(b):
    """A launch that starts without a native child: ``ondemand``, or the implicit ``auto`` of a never-used Agent."""
    return getattr(b, 'ondemand', False) or getattr(b, 'implicit_cold', False)


class Binding:
    def __init__(self, d, name):
        from provider_backends.omp import worker
        from provider_core.pathing import session_filename_for_agent
        self.d, self.name = d, name
        self.layout = layout = d._layout
        self.rt = rt = d._registry.get(name)
        spec = d._registry.spec_for(name)
        require(worker.enabled(spec) and rt and rt.provider == 'omp' and rt.managed_by == 'ccbd'
                and rt.desired_state == 'mounted' and rt.state == AgentState.IDLE and rt.terminal_backend == 'tmux'
                and rt.binding_source == 'provider-session' and rt.pane_state == 'alive'
                and rt.project_id == layout.project_id and rt.pane_id and rt.tmux_socket_path
                and rt.runtime_ref == 'tmux:' + rt.pane_id and rt.active_pane_id == rt.pane_id
                and rt.health in ('healthy', 'restored') and rt.binding_generation == rt.runtime_generation
                and rt.binding_generation > 0, 'runtime_unknown')
        self.session = layout.ccb_dir / session_filename_for_agent('omp', name)
        require(rt.session_file and Path(rt.session_file) == self.session, 'session_file_conflict')
        data = _read(self.session)
        self.sessions = layout.agent_provider_state_dir(name, 'omp') / 'sessions'
        self.cwd = Path(data['work_dir']).resolve(strict=True)
        self.editor = data['omp_draft_guard_socket']
        self.digest = worker.signature(spec)
        self.launch = data['ccb_session_id']
        self.native_id = data.get('omp_session_id')
        self.workspace = data['workspace_path']
        self.restore = data.get('omp_restore_enabled')
        self.ondemand = data.get('omp_worker_mode') == 'ondemand'
        # The implicit ``auto`` of a never-used Agent starts childless too: the launch's own
        # record, read only after the sidecar was proven to be this Agent's.
        self.implicit_cold = data.get('omp_worker_cold') is True
        require(data.get('active') is not False and data.get('agent_name') == name and data.get('provider') == 'omp'
                and data.get('ccb_project_id') == rt.project_id and self.launch
                and (not rt.session_id or rt.session_id == self.native_id)
                and data.get('pane_id') == rt.pane_id and data.get('tmux_socket_path') == rt.tmux_socket_path
                and data.get('omp_worker_signature') == self.digest and data.get('omp_session_dir') == str(self.sessions)
                and data.get('runtime_dir') == str(layout.agent_provider_runtime_dir(name, 'omp'))
                and data.get('workspace_path') == rt.workspace_path
                and Path(data['start_dir']).resolve(strict=True) == layout.ccb_dir.parent.resolve(strict=True)
                and self.cwd in (Path(rt.workspace_path).resolve(strict=True), layout.ccb_dir.parent.resolve(strict=True)),
                'session_conflict')
        self.pid = _pane_pid(rt, self.launch)
        self.born = worker.process(self.pid)[1]
        require(rt.runtime_pid in (None, self.pid) and Path(f'/proc/{self.pid}/cwd').resolve(strict=True) == self.cwd,
                'worker_conflict')
        self.lease = _read(layout.ccbd_lease_path)
        require(self.lease['ccbd_pid'] == os.getpid() and self.lease['mount_state'] == 'mounted'
                and self.lease['project_id'] == rt.project_id and rt.daemon_generation == self.lease['generation'],
                'lease_conflict')
        self.identity = dict(project_id=rt.project_id, actor=name, launch=self.launch, cwd=str(self.cwd),
                             daemon=rt.daemon_generation,
                             signature=self.digest, owner=self.pid, born_at=self.born, pane=rt.pane_id,
                             binding=rt.binding_generation, runtime=rt.runtime_generation, socket=rt.tmux_socket_path)

    def first_launch(self):
        """The native session a cold pane may open for its first task, from the binding as it is now.

        ``None`` keeps history that cannot be restored pending. ``{}`` is a
        fresh session, allowed only when no native history is bound; a dict
        names the exact prior session the pane must restore. ``ondemand`` takes
        a launch without restorable history at its word; the implicit ``auto``
        of a never-used Agent opens fresh only while its own launch still shows
        that nothing was ever opened. A mismatch, a foreign observation or a
        record that cannot be read is not "unused", and stays pending.
        """
        from provider_backends.omp.session import resume_binding_for_launch
        from provider_backends.omp.worker import NEVER_OPENED, cold_fresh
        if self.restore is False:
            return {}
        binding = resume_binding_for_launch(self.session, agent_name=self.name, project_id=self.rt.project_id,
                                            work_dir=Path(self.workspace), session_dir=self.sessions)
        status = binding['omp_resume_status']
        if status == 'exact_session_ready':
            return dict(session_id=binding['omp_resume_session_id'], session_path=binding['omp_resume_session_path'])
        if self.implicit_cold:
            return {} if status == NEVER_OPENED else None
        return {} if cold_fresh(status) else None

    def checkpoint(self, probe):
        from provider_backends.omp.checkpoint import checkpoint
        require(not self.native_id or self.native_id == probe['session_id'], 'native_session_conflict')
        return checkpoint(probe, work_dir=self.cwd, session_dir=self.sessions)

    def call(self, op, *, commit=None, **fields):
        from provider_backends.omp import worker
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(16 if op == 'sleep' else 5)
            conn.connect(str(worker.endpoint(self.editor)))
            require(worker.peer(conn) == self.pid and worker.process(self.pid)[1] == self.born, 'owner_conflict')
            request = dict(operation=op, **self.identity, generation=self.lease['generation'], **fields)
            if commit:
                require(_pane_pid(self.rt, self.launch) == self.pid, 'pane_changed')
                with self.d._chain_transition_lock:
                    commit()
                    worker.send(conn, request)
            else:
                worker.send(conn, request)
            response = worker.receive(conn)
            if 'error' in response:
                raise ConnectionError(response['error'])
            if 'probe' in response:
                require(worker.process(response['child']) == (self.pid, response['born']), 'child_conflict')
                require(not self.native_id or response['probe'].get('session_id') == self.native_id,
                        'native_session_conflict')
            return response


class WorkerSlot:
    idle_s = 1800
    min_resident_s = 600
    probe_interval = 30

    def __init__(self, coordinator, name):
        self.owner = coordinator
        self.now = coordinator._monotonic
        self.name = name
        self.d = coordinator._dispatcher
        self.idle_s, self.min_resident_s, self.probe_interval = self._timing(self.d)
        self.path = self.d._layout.agent_dir(name) / 'hibernation.json'
        self.summary = {'residency_state': 'unknown'}
        self.next_probe = self.now()
        self.not_before = self.next_probe + self.min_resident_s
        self.sample = self.ready = None

    @classmethod
    def _timing(cls, dispatcher) -> tuple[int, int, int]:
        """``(idle_s, min_resident_s, probe_interval_s)`` of the project's ``[residency]``; the class defaults while it is absent."""
        section = getattr(getattr(dispatcher, '_config', None), 'residency', None)
        return (getattr(section, 'idle_s', cls.idle_s), getattr(section, 'min_resident_s', cls.min_resident_s),
                getattr(section, 'probe_interval_s', cls.probe_interval))

    def due(self, now):
        return now >= self.next_probe and self.summary['residency_state'] not in ('hibernated', 'cold')

    def guard(self, b=None):
        d, name = self.d, self.name
        require(not self.owner._closed and not gate_reason(d, name) and not policy_reason(d, name)
                and not dispatch_suspended(d), 'dispatch_blocked')
        if b:
            from provider_backends.omp.worker import signature
            rt = d._registry.get(name)
            require(_same_binding(rt, b.rt) and rt.dispatch_idle_since == b.rt.dispatch_idle_since
                    and signature(d._registry.spec_for(name)) == b.digest, 'generation_changed')
            lease = _read(d._layout.ccbd_lease_path)
            require(all(lease.get(k) == b.lease.get(k) for k in ('generation', 'daemon_instance_id', 'ccbd_pid', 'mount_state')),
                    'lease_changed')

    def can_claim(self, candidate=None):
        ready = self.ready
        if not ready:
            return False
        b, job_id, child, born, expiry = ready
        try:
            from provider_backends.omp.worker import process
            self.guard(b)
            # The dispatcher rechecks the exact mailbox head and payload under
            # the claim lock. Never scan the entire ledger on a foreground tick.
            return (self.now() < expiry and bool(job_id) and candidate in (None, job_id)
                    and job_id in self.d._state.queued_items_for(TargetKind.AGENT, self.name)
                    and process(b.pid)[1] == b.born and process(child) == (b.pid, born))
        except (Blocked, OSError, IndexError, KeyError, ValueError):
            return False

    def _phase(self, phase, reason=None):
        self.summary = dict(residency_state=phase, residency_reason=reason)
        self.next_probe = self.now() + self.probe_interval

    def _save(self, b, phase, cp, old):
        # The final hibernated save runs after the supervisor call, outside the
        # dispatcher commit block, so the shared record lock — not the
        # dispatcher lock alone — excludes a concurrent move rebind here.
        with self.owner._lock, file_lock(checkpoint_guard_path(self.path)):
            require(not self.owner._closed, 'closed')
            atomic_write_json(self.path, dict(binding=b.identity, phase=phase, checkpoint=cp, previous=old))
            self._phase(phase)

    def _load(self, b):
        try:
            saved = _read(self.path)
        except FileNotFoundError:
            return None
        require(saved['binding'] == b.identity, 'checkpoint_owner_changed')
        require(saved['phase'] in CHECKPOINT_PHASES, 'checkpoint_invalid')
        return saved

    def observe(self, obs):
        self.ready = None
        if obs.reason != ResidencyReason.IDLE or obs.pending_count or obs.summary_drift:
            self.sample = None
            return
        try:
            self.guard()
            b = Binding(self.d, self.name)
            saved = self._load(b)
            status = b.call('status')
            if status['phase'] == 'cold':
                # Nothing is open and nothing is owed: only a queued head opens this pane.
                self.sample = None
                self._phase('cold')
                return
            if status['phase'] == 'hibernated':
                if saved is None:
                    # A lifecycle path settled this pane and dropped the record;
                    # the worker still holds the exact checkpoint. Adopt it, never wake it here.
                    self._adopt(b, status)
                self._phase('hibernated')
                return
            if status['phase'] == 'waking' and (saved or _childless(b)):
                # Demand disappeared after a wake. Finish only the instance
                # already under way, without issuing a claim or another wake.
                cp = None
                if saved:
                    native_key(status)
                    require(saved['phase'] == 'waking', 'unexpected_instance')
                    self._confirm_resident(saved, b, status)
                    cp = saved['checkpoint']
                else:
                    self._ready(status)

                def settle():
                    self.guard(b)
                    quiet(self.d, self.name, b.rt, 0)

                b.call('publish', checkpoint=cp, pid=status['child'], commit=settle)
                self.not_before = self.now() + self.min_resident_s
                with self.d._chain_transition_lock:
                    settle()
                    if saved:
                        self.path.unlink()
                self._phase('resident')
                return
            require(status['phase'] == 'resident', 'transition_unconfirmed')
            self._phase('resident')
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
            if now < max(self.not_before, self.sample[1] + self.idle_s):
                return
            self._hibernate(b, status, self.idle_s)
        except Exception as exc:
            self.sample = None
            reason = str(exc) if isinstance(exc, Blocked) else type(exc).__name__
            self._phase('resident' if self.summary['residency_state'] == 'resident' else 'unknown', reason)

    def _forget_instance(self):
        """The instance is leaving: no job may be addressed at it any more."""
        self.ready = self.sample = None

    def _at_rest(self, b, delay, never_routed=False):
        """The dispatcher and ledgers at rest. The automatic exit keeps the plain four-argument check."""
        if never_routed:
            quiet(self.d, self.name, b.rt, delay, never_routed=True)
        else:
            quiet(self.d, self.name, b.rt, delay)

    def _prepare_exit(self, b, status, delay, never_routed=False):
        """At rest, then the checkpoint sealed from the live probe and the native history."""
        self._at_rest(b, delay, never_routed)
        return b.checkpoint(status['probe']), status['probe']['runtime_instance_id']

    def _confirm_slept(self, b, cp, result):
        require(result['phase'] == 'hibernated', 'sleep_not_confirmed')
        require(b.checkpoint(cp) == cp, 'history_changed')

    def _hibernate(self, b, status, delay, *, never_routed=False):
        """The exit itself. ``delay`` is the dispatch idle window the automatic exit waits
        for; a manual sleep passes 0 and waits for nothing, and may let the ledgers
        stand in for a summary that was never written (``quiet``).

        The dispatcher and ledgers are at rest now and again under the dispatcher
        lock, the checkpoint is sealed, and the intent is durable before the sleep
        leaves. None of that depends on how long the instance was resident.
        """
        cp, old = self._prepare_exit(b, status, delay, never_routed)
        self.sample = None

        def commit():
            self.guard(b)
            self._at_rest(b, delay, never_routed)
            self._forget_instance()
            self._save(b, 'quiescing', cp, old)

        result = b.call('sleep', before=status['probe'], born=status['born'], checkpoint=cp, commit=commit)
        self._confirm_slept(b, cp, result)
        self.guard(b)
        self._save(b, 'hibernated', cp, old)

    def sleep(self):
        """A sleep nobody's idle timer asked for: the automatic exit without its timing.

        Ownership, the gate, a dispatcher and ledger at rest, the sealed checkpoint and
        the durable intent all stand; only the idle window and the minimum residence go.
        """
        try:
            self._sleep()
        except Exception as exc:
            self.sample = None
            self._phase(self.summary['residency_state'], str(exc) if isinstance(exc, Blocked) else type(exc).__name__)
            raise

    def _sleep(self):
        self.guard()
        b = Binding(self.d, self.name)
        saved = self._load(b)
        status = b.call('status')
        if status['phase'] in ('cold', 'hibernated'):
            # Nothing is open. A hibernated pane whose record is gone is adopted, never woken.
            if status['phase'] == 'hibernated' and saved is None:
                self._adopt(b, status)
            self._forget_instance()
            self._phase(status['phase'])
            return
        require(status['phase'] == 'resident', 'transition_unconfirmed')
        self._phase('resident')
        native_key(status)
        if saved:
            self._confirm_resident(saved, b, status)
            with self.d._chain_transition_lock:
                self.guard(b)
                self.path.unlink()
        self._hibernate(b, status, 0, never_routed=True)

    def _adopt(self, b, status):
        """Take the checkpoint a hibernated worker holds for a daemon record that is truly absent.

        A lifecycle path may settle this pane and drop its record; the worker
        then keeps the sealed checkpoint itself. Only that answer, from the
        authenticated pane, checked against the native history it names and the
        session the launch bound, may stand in for the record. A corrupt record
        or one naming another binding is refused before or during this, never
        overwritten.
        """
        require(status['phase'] == 'hibernated', 'missing_checkpoint')
        response = b.call('held')
        require(response.get('phase') == 'hibernated', 'not_hibernated')
        cp = response.get('checkpoint')
        require(isinstance(cp, dict) and all(isinstance(cp.get(key), str) and cp[key]
                for key in ('session_id', 'session_path', 'leaf_id')), 'checkpoint_invalid')
        try:
            require(b.checkpoint(cp) == cp, 'history_changed')
        except (OSError, ValueError):
            raise Blocked('history_changed') from None
        with self.d._chain_transition_lock:
            self.guard(b)
            require(self._load(b) is None, 'record_conflict')
            self._save(b, 'hibernated', cp, None)
        return dict(binding=b.identity, phase='hibernated', checkpoint=cp, previous=None)

    @staticmethod
    def _confirm_resident(saved, b, status):
        # The same instance can only be the survivor of a rejected exit.
        p = status['probe']
        if p['runtime_instance_id'] == saved['previous']:
            require(saved['phase'] == 'quiescing' and p['session_id'] == saved['checkpoint']['session_id'],
                    'stale_instance')
        else:
            require(saved['phase'] == 'waking', 'unexpected_instance')
            WorkerSlot._confirm_history(b, p, saved['checkpoint'])

    @staticmethod
    def _confirm_history(b, probe, cp):
        # OMP appends session_exit/session_activation. Only the raw marker
        # leaf may differ; checkpoint() independently validates the replay leaf.
        current = b.checkpoint(probe)
        require(dict(current, leaf_id=cp['leaf_id']) == cp, 'resume_mismatch')

    def activate(self, obs):
        self.ready = self.sample = None
        try:
            self._activate(obs)
        except Exception as exc:
            self._phase('wake_blocked', str(exc) if isinstance(exc, Blocked) else type(exc).__name__)
            raise

    def _activate(self, obs=None):
        """Wake the pane for a demand head, or for ``None``: a wake no demand asked for.

        Both run the same protected restore. Without a head the gate is fresh and the
        dispatcher and ledgers are rechecked at rest before anything is sent, and the
        pane ends resident with no claim: the next real head claims it.
        """
        self.guard()
        b = Binding(self.d, self.name)
        saved = self._load(b)
        status = b.call('status')
        if saved is None and status['phase'] == 'hibernated':
            saved = self._adopt(b, status)

        def commit():
            self.guard(b)
            if obs is None:
                quiet(self.d, self.name, b.rt, 0, never_routed=True)
                return
            scan = scan_demand(self.d, self.name)
            require(scan.head and scan.head.kind in (HEAD_REQUEST, HEAD_REPLY) and not scan.active_job_id
                    and scan.head.fingerprint == obs.head.fingerprint and scan.head.reason == obs.head.reason,
                    'head_changed')

        if saved:
            cp, old = saved['checkpoint'], saved['previous']
            if status['phase'] != 'resident':
                require(b.checkpoint(cp) == cp, 'history_changed')
            if status['phase'] == 'hibernated':
                def wake_commit():
                    commit()
                    self._save(b, 'waking', cp, old)
                b.call('wake', checkpoint=cp, commit=wake_commit)
                status = self._await_wake(b)
            native_key(status)
            if status['phase'] == 'waking':
                require(status['probe']['runtime_instance_id'] != old, 'stale_instance')
                self._confirm_history(b, status['probe'], cp)
                b.call('publish', checkpoint=cp, pid=status['child'], commit=commit)
                self.not_before = self.now() + self.min_resident_s
            else:
                require(status['phase'] == 'resident', 'unconfirmed_transition')
                self._confirm_resident(saved, b, status)
            with self.d._chain_transition_lock:
                commit()
                self.path.unlink()
        elif _childless(b) and status['phase'] in ('cold', 'waking'):
            # First launch, for this head alone. The pane opens exactly what its
            # binding allows now: the prior session, or a fresh one only when no
            # native history is bound. History that cannot be restored stays pending.
            # A wake an earlier attempt left opening is only waited for, never repeated.
            target = b.first_launch()
            require(target is not None, 'history_without_checkpoint')
            if status['phase'] == 'cold':
                b.call('wake', checkpoint=None, commit=commit)
            status = self._await_wake(b, fresh=not target)
            if target:
                require(status['probe']['session_id'] == target['session_id'], 'resume_mismatch')
            b.call('publish', checkpoint=None, pid=status['child'], commit=commit)
            self.not_before = self.now() + self.min_resident_s
        else:
            require(status['phase'] == 'resident', 'missing_checkpoint')
            if obs is None:
                # Already awake: nothing to open, publish or claim.
                with self.d._chain_transition_lock:
                    commit()
                self._phase('resident')
                return
        self._ready(status)
        with self.d._chain_transition_lock:
            commit()
            self._phase('resident')
            if obs is not None:
                self.ready = b, obs.head.job_id, status['child'], status['born'], self.now() + 15
            self.next_probe = self.now() + 10

    def _await_wake(self, b, *, fresh=False):
        """The status of the child a wake opened; one that ended or stays unready is refused."""
        deadline = self.now() + 30
        while True:
            self.guard()
            try:
                status = b.call('status')
                if status['phase'] != 'waking':
                    require('probe' in status, 'wake_failed')
                    return status
                if status['probe'].get('state') == 'idle' or (fresh and status['probe'].get('ingress_ready') is True):
                    return status
                require(self.now() < deadline, 'native_not_ready')
            except ConnectionError:
                if self.now() >= deadline:
                    raise
            time.sleep(0.08)

    @staticmethod
    def _ready(status):
        """The instance may take work; a merely busy one is reported, never a failed launch."""
        probe = status['probe']
        if (probe.get('residency_version') == 1 and probe.get('pid') == status['child']
                and probe.get('session_id') and probe.get('runtime_instance_id')
                and probe.get('state') == 'blocked' and probe.get('reason') in (
                    'native_busy', 'native_tool', 'background_work', 'pending_messages', 'model_busy')):
            raise NativeBusy(probe['reason'])
        require(probe.get('residency_version') == 1 and probe.get('pid') == status['child']
                and probe.get('session_id') and probe.get('runtime_instance_id')
                and (probe.get('state') == 'idle' or (probe.get('ingress_ready') is True
                     and probe.get('reason') in ('session_not_persisted', 'session_path_unavailable'))),
                probe.get('reason') or 'native_unknown')
