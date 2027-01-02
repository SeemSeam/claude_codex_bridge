"""The gate every path that destroys an agent pane shares for a worker-owned agent.

Two workers own a native session outside the dispatcher's accounting: the
non-OMP residency supervisor (``managed``) and the dedicated OMP pane
(``workers``). The registry reports IDLE as soon as no job is claimed while the
native session may still be mid-turn, in a tool or in background work, so queue
depth and ``AgentState`` prove nothing about such a pane. Only the worker's own
answer does, and only a worker whose identity is proven (registry record,
session sidecar, pane process, project lease) is asked at all.

``settle`` is the transaction. It asks the worker, hibernates an idle resident
cooperatively (the exact checkpoint is sealed first and the native child closes
itself) and confirms that no child is left. Nothing here kills or signals. A
worker that is busy, mid-transition, cannot be authenticated or whose daemon
record names another binding raises :class:`WorkerBusy`, and the caller leaves
the pane untouched. One refusal is typed apart: a stopped, unbound agent's own
interrupted wake (:class:`WorkerWakeUnproven`), which a start may fail closed on
for that agent alone.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
import json
from pathlib import Path
import os
from typing import Callable
import re
import subprocess
from types import SimpleNamespace

from agents.models import AgentState
from ccbd import interactive_hibernation, interactive_hibernation_restart
from ccbd.services.dispatcher_runtime.residency_runtime import managed, workers
from storage.locks import file_lock
from provider_core.pathing import session_filename_for_agent

WORKER_NOT_SETTLED = 'worker_not_settled'
# Phases of a worker that holds no native child.
RESTING = frozenset({'cold', 'hibernated', 'blocked'})
PANE_QUERY_S = 2
# What a worker launch leaves in the session sidecar; a record carrying any of them started a worker.
WORKER_RECORD_KEYS = ('ccb_worker_socket', 'ccb_worker_signature', 'ccb_worker_mode', 'omp_worker_signature',
                      'omp_worker_mode')
PANE_FIELDS = '#{pane_id}|#{pane_dead}|#{@ccb_agent}|#{@ccb_session_id}'
# tmux's own words for a server that is not there. Any other failure proves nothing.
NO_SERVER = re.compile(r'no server running on|error connecting to .*: (No such file or directory|Connection refused)')


class WorkerBusy(RuntimeError):
    """The worker is not proven settled; nothing of its pane may be destroyed."""

    def __init__(self, reason: str) -> None:
        self.reason = str(reason)
        super().__init__(self.reason)


class WorkerUnproven(WorkerBusy):
    """The worker's identity could not be proven; its pane may or may not be a worker's."""


class WorkerWakeUnproven(WorkerBusy):
    """A stopped, unbound agent's own interrupted wake that nothing durable proves.

    Nothing is launched and its pane, record and history stay as they are. A start may fail
    closed for this one agent and keep its others; every other ``WorkerBusy`` still refuses
    the whole operation. ``detail`` is the restart boundary's local diagnosis.
    """

    def __init__(self, reason: str, detail: str | None = None) -> None:
        super().__init__(reason)
        self.detail = detail


@dataclass(frozen=True)
class SettledWorker:
    """A worker that holds no native child, with the checkpoint sealed for its next open."""

    agent_name: str
    kind: str
    phase: str
    supervisor: int
    supervisor_born: int
    checkpoint: dict | None
    hibernated: bool
    # Set by ``settle(defer_record_drop=True)``: drops the daemon record of this binding once its
    # pane is surely going. Until then the record stays, as a worker that is not destroyed needs it.
    drop_record: Callable[[], None] | None = field(default=None, compare=False, repr=False)

    def to_record(self) -> dict[str, object]:
        return {
            'agent_name': self.agent_name,
            'kind': self.kind,
            'phase': self.phase,
            'supervisor': self.supervisor,
            'supervisor_born': self.supervisor_born,
            'checkpoint': self.checkpoint,
            'hibernated': self.hibernated,
        }


def owned(dispatcher, agent_name: str) -> bool:
    """Whether a worker owns the agent's pane: by the policy now, or by the launch that started it."""
    return (interactive_hibernation.retained(getattr(dispatcher, '_layout', None), agent_name)
            or _owner(dispatcher, agent_name) is not None)


def inspect(dispatcher, agent_name: str, *, project_stop: bool = False) -> SettledWorker | None:
    """What ``settle`` would find, with nothing changed; ``None`` when no worker owns the agent's pane.

    Raises ``WorkerBusy`` wherever ``settle`` would and for the same reasons: the identity proof,
    the worker's status, the durability of its history and the ownership of its record are all
    checked here, before any worker is asked to close. Only ``status`` is sent, so a caller that
    must learn about every worker first can refuse without having touched any of them.
    """
    return _run(dispatcher, agent_name, hibernate=False, project_stop=project_stop)


def settle(dispatcher, agent_name: str, *, defer_record_drop: bool = False,
           project_stop: bool = False) -> SettledWorker | None:
    """``None`` when no worker owns the agent's pane; otherwise the worker once it holds no child.

    Raises ``WorkerBusy`` for anything in between: a resident still processing, a
    worker mid-transition, or a pane that may be a worker's but cannot be authenticated.

    With ``defer_record_drop`` the daemon record of the binding is kept and returned as
    ``SettledWorker.drop_record``, for a caller that destroys panes only once every worker settled.
    """
    return _run(dispatcher, agent_name, hibernate=True, defer_record_drop=defer_record_drop, project_stop=project_stop)


def _run(dispatcher, agent_name: str, *, hibernate: bool, defer_record_drop: bool = False,
         project_stop: bool = False) -> SettledWorker | None:
    if interactive_hibernation.retained(getattr(dispatcher, '_layout', None), agent_name):
        if not project_stop:
            raise WorkerBusy('interactive_hibernation_active')
        try:
            checkpoint = interactive_hibernation_restart.inspect_sleep(dispatcher, agent_name)
        except Exception as exc:
            raise WorkerBusy(_reason(exc)) from exc
        return SettledWorker(agent_name, 'interactive', 'hibernated', 0, 0, checkpoint, True)
    kind = _owner(dispatcher, agent_name)
    if kind is None:
        return None
    try:
        return _attempt(dispatcher, agent_name, kind, hibernate=hibernate, defer_record_drop=defer_record_drop,
                        project_stop=project_stop)
    except WorkerUnproven:
        if _pane_absent(dispatcher, agent_name):
            return None
        raise


def launch_past_worker(dispatcher, agent_name: str, launch, *, placeholder: Callable[[str, str], bool] | None = None,
                       retained_pane=None, native_launch=None):
    """Run ``launch``, which replaces the agent's pane, behind a settled worker.

    The slow part, a cooperative hibernation, runs first and outside the
    dispatcher lock. The lock is then held from the last proof that no child
    exists until the pane is replaced: a wake, a sleep and a new mailbox head
    each need it, so none can land on the worker in between. ``dispatcher`` is
    ``None`` for a caller without one; no worker is owned then.

    ``placeholder`` is what a start that created its namespace in this call may
    add: asked with the socket and the pane the agent's launch record names, it
    answers live whether that pane is the start's own never-launched one. A
    worker that cannot be proven is replaced on it only when the agent's own
    records say a graceful stop retired that worker (:func:`_replaced_placeholder`);
    a pane tmux does not list releases the worker as before, and every other case
    refuses as it always did.

    ``retained_pane`` supplies the destination and slot proof when a sealed
    interactive pane must be reattached without starting its provider.
    The one refusal typed here is :class:`WorkerWakeUnproven`: the restart boundary's
    ``WakeUnproven`` for a stopped, unbound agent's own interrupted wake, with or without a
    ``retained_pane`` that proves a destination.
    """
    if native_launch is not None:
        from provider_backends.residency.native_pane import WORKER_HANDOFF_PROVIDERS
        from provider_backends.residency.worker_handoff import handoff_path

        provider = dispatcher._registry.spec_for(agent_name).provider
        if provider in WORKER_HANDOFF_PROVIDERS and os.path.lexists(
                handoff_path(dispatcher._layout, agent_name, provider)):
            if retained_pane is None:
                raise WorkerBusy('placeholder_unproven')
            socket, pane, namespace_ref, prove = retained_pane
            context, command, plan = native_launch
            try:
                migrated = interactive_hibernation_restart.restore_worker_sleep(
                    dispatcher, agent_name, context=context, command=command, plan=plan,
                    socket=socket, pane=pane, proves_pane=prove, namespace_ref=namespace_ref, list_panes=_panes,
                )
            except Exception as exc:
                raise _refusal(exc) from exc
            if migrated is not None:
                return migrated
    if interactive_hibernation.retained(getattr(dispatcher, '_layout', None), agent_name):
        if retained_pane is None:
            raise _refused_without_pane(dispatcher, agent_name)
        socket, pane, namespace_ref, prove = retained_pane
        try:
            return interactive_hibernation_restart.restore_sleep(
                dispatcher, agent_name, socket=socket, pane=pane,
                proves_pane=prove, namespace_ref=namespace_ref, list_panes=_panes,
            )
        except Exception as exc:
            raise _refusal(exc) from exc
    kind = None if dispatcher is None else _owner(dispatcher, agent_name)
    if kind is None:
        return launch()
    try:
        _attempt(dispatcher, agent_name, kind, hibernate=True)
    except WorkerUnproven:
        if _pane_absent(dispatcher, agent_name):
            return launch()
        if placeholder is None or not _replaced_placeholder(
                dispatcher, agent_name, kind, placeholder, native_takeover=native_launch is not None):
            raise
        return launch()
    with getattr(dispatcher, '_chain_transition_lock', None) or nullcontext():
        _attempt(dispatcher, agent_name, kind, hibernate=True)
        return launch()


def _refusal(exc: Exception) -> WorkerBusy:
    """A restart boundary's typed wake refusal keeps its type; every other failure is an ordinary refusal."""
    if isinstance(exc, interactive_hibernation_restart.WakeUnproven):
        return WorkerWakeUnproven(_reason(exc), getattr(exc, 'detail', None))
    return WorkerBusy(_reason(exc))


def _refused_without_pane(dispatcher, agent_name: str) -> WorkerBusy:
    """The refusal for a retained interactive record the start has no proven destination pane for.

    Only the stopped, unbound agent's own interrupted wake is typed here, exactly as it is
    through ``restore_sleep``; any other retained record keeps the ordinary refusal.
    """
    try:
        interactive_hibernation_restart.refuse_unproven_wake(dispatcher, agent_name)
    except interactive_hibernation_restart.WakeUnproven as exc:
        return _refusal(exc)
    return WorkerBusy('interactive_hibernation_active')


def source_for(paths, registry):
    """What ``settle`` reads from a dispatcher, for a caller that holds only the project's paths and registry."""
    agents = {}
    for agent_name in registry.list_known_agents():
        try:
            agents[agent_name] = registry.spec_for(agent_name)
        except Exception:
            continue
    return SimpleNamespace(_layout=paths, _registry=registry, _config=SimpleNamespace(agents=agents))


def _owner(dispatcher, agent_name: str) -> str | None:
    """``'managed'`` or ``'omp'``; ``'unknown'`` when the launch record cannot be read."""
    try:
        if managed.selected(dispatcher, agent_name):
            return 'managed'
        if workers.selected(dispatcher, agent_name):
            return 'omp'
        if managed.retained(dispatcher, agent_name):
            return 'managed'
        if workers.retained(dispatcher, agent_name):
            return 'omp'
    except Exception:
        return 'unknown'
    return None


def _attempt(dispatcher, agent_name: str, kind: str, *, hibernate: bool, defer_record_drop: bool = False,
             project_stop: bool = False) -> SettledWorker:
    bind = workers.Binding if kind == 'omp' else managed.Binding
    try:
        b = bind(dispatcher, agent_name)
    except Exception as exc:
        # Only a worker that could not be authenticated may turn out to have no pane at all.
        raise WorkerUnproven(_reason(exc)) from exc
    try:
        if kind == 'omp':
            return _settle_omp(dispatcher, agent_name, b, hibernate=hibernate,
                               defer_record_drop=defer_record_drop, project_stop=project_stop)
        return _settle_managed(dispatcher, agent_name, b, hibernate=hibernate,
                               defer_record_drop=defer_record_drop, project_stop=project_stop)
    except WorkerBusy:
        raise
    except Exception as exc:
        raise WorkerBusy(_reason(exc)) from exc


def _settle_managed(dispatcher, agent_name, b, *, hibernate: bool, defer_record_drop: bool,
                    project_stop: bool) -> SettledWorker:
    provider = dispatcher._registry.spec_for(agent_name).provider
    status = managed.status_of(b, b.call('status'))
    checkpoint, hibernated = status['checkpoint'], False
    if status['child'] is not None:
        # A waking child is a restore under way; only a resident may be asked to hibernate.
        if status['phase'] != 'resident':
            raise workers.Blocked(status['phase'])
        managed.native_key(status)  # The native reason itself when the session is still processing.
        checkpoint = status['checkpoint']
        if checkpoint is None:
            # History that is not durable yet: closed by a kill, this session could never be restored.
            raise workers.Blocked('not_durable')
    elif status['phase'] not in RESTING:
        raise workers.Blocked(status['phase'])
    _checkpoint, record = _owned_record(dispatcher, agent_name, b)  # proven this binding's before anything is closed
    if status['child'] is not None and hibernate:
        slept = b.call('sleep', before=status['probe'], born=status['born'], checkpoint=checkpoint)
        if project_stop and provider in {'pi', 'opencode', 'codex', 'claude'}:
            workers.require(not slept.get('detail'), 'worker_processes_left')
        status = managed.status_of(b, b.call('status'))
        if status['child'] is not None or status['phase'] != 'hibernated' or status['checkpoint'] != checkpoint:
            raise workers.Blocked('sleep_not_confirmed')
        hibernated = True
    finish = None
    if project_stop and provider in {'pi', 'opencode', 'codex', 'claude'} and status['phase'] == 'hibernated':
        workers.require(status.get('detail') != 'processes_left', 'worker_processes_left')
    if project_stop and defer_record_drop and hibernate and status['phase'] == 'hibernated':
        finish = _managed_handoff(b, provider, status, record)
    if finish is None:
        finish = _release_record(record if hibernate else None, deferred=defer_record_drop, identity=b.identity)
    return SettledWorker(agent_name, 'managed', status['phase'], b.pid, b.born, checkpoint, hibernated, finish)


def _managed_handoff(b, provider, status, record):
    native_frame = provider == 'pi' and status.get('native_frame_retained') is True
    mailbox_only = provider in {'pi', 'opencode', 'codex', 'claude'} and status.get('mailbox_only') is True
    if not (native_frame or mailbox_only):
        return None

    from provider_backends.residency.worker_handoff import managed_guard

    guarded = status['checkpoint']
    managed_guard(b.state_dir, b.identity, guarded)
    sealed = guarded
    if provider == 'opencode':
        from provider_backends.opencode.interactive_residency import checkpoint, terminal_supported
        from provider_backends.residency.native_pane import NativeConflict

        if not terminal_supported(b.d._registry.spec_for(b.name), workers._read(b.session)):
            return None
        workers.require(guarded.get('opencode_work_dir') == str(b.cwd), 'checkpoint_owner_changed')
        try:
            sealed = checkpoint(b.state_dir / 'data', b.cwd, guarded['session_id'])
        except NativeConflict as exc:
            if exc.reason == 'not_durable':
                return None  # a fresh worker has no conversation to transfer
            raise
    if provider in {'codex', 'claude'}:
        from provider_backends.residency.native_pane import NativeConflict

        try:
            if provider == 'codex':
                from provider_backends.codex.interactive_residency import checkpoint

                sealed = checkpoint(b.state_dir / 'home' / 'sessions', b.cwd, guarded['session_id'], guarded.get('path'))
            else:
                from provider_backends.claude.interactive_residency import checkpoint

                sealed = checkpoint(b.state_dir / 'home' / '.claude' / 'projects', b.cwd,
                                    guarded['session_id'], guarded['session_path'])
                workers.require(sealed['revision'] == guarded['revision'], 'history_changed')
        except NativeConflict as exc:
            if exc.reason == 'not_durable':
                return None
            raise
    finish = _seal_worker_handoff(b, provider, b.rt.workspace_path, sealed, record,
                                  retain_screen=native_frame, guard_checkpoint=guarded)
    workers.require(managed.status_of(b, b.call('status')) == status, 'checkpoint_conflict')
    return finish


def _settle_omp(dispatcher, agent_name, b, *, hibernate: bool, defer_record_drop: bool, project_stop: bool) -> SettledWorker:
    status = b.call('status')
    checkpoint, hibernated = None, False
    if status['phase'] == 'resident':
        workers.native_key(status)
        checkpoint = b.checkpoint(status['probe'])
    elif status['phase'] not in RESTING:
        raise workers.Blocked(status['phase'])
    saved, record = _owned_record(dispatcher, agent_name, b)  # proven this binding's before anything is closed
    if status['phase'] == 'resident' and hibernate:
        b.call('sleep', before=status['probe'], born=status['born'], checkpoint=checkpoint)
        if b.call('status')['phase'] != 'hibernated':
            raise workers.Blocked('sleep_not_confirmed')
        if b.checkpoint(checkpoint) != checkpoint:
            raise workers.Blocked('history_changed')
        hibernated = True
    # Without a child the OMP worker names the checkpoint it holds only to an authenticated `held`
    # request, and the slot rebuilds the record for this same proven pane if the pane outlives the
    # transaction. The record of a binding whose pane is replaced is dropped instead: left behind, it
    # blocks the next launch.
    # What was merely inspected neither loses its record nor is handed a way to drop it.
    phase = 'hibernated' if hibernated else status['phase']
    sealed = checkpoint if hibernated else saved
    if project_stop and defer_record_drop and hibernate and phase == 'hibernated':
        sealed, finish = _seal_omp_handoff(b, sealed, record)
    else:
        finish = _release_record(record if hibernate else None, deferred=defer_record_drop, identity=b.identity)
    return SettledWorker(agent_name, 'omp', phase, b.pid, b.born, sealed, hibernated, finish)


def _seal_omp_handoff(b, checkpoint, record):
    held = b.call('held')
    sealed = held.get('checkpoint')
    workers.require(held.get('phase') == 'hibernated' and isinstance(sealed, dict)
                    and (checkpoint is None or checkpoint == sealed) and b.checkpoint(sealed) == sealed,
                    'checkpoint_conflict')
    finish = _seal_worker_handoff(b, 'omp', b.workspace, sealed, record)
    workers.require(b.call('held') == held, 'checkpoint_conflict')
    return sealed, finish


def _seal_worker_handoff(b, provider, workspace, checkpoint, record, *, retain_screen=True,
                         guard_checkpoint=None):
    from provider_backends.residency.worker_handoff import handoff_path
    from storage.atomic import atomic_write_json
    from terminal_runtime.retained_frame import capture

    path = handoff_path(b.layout, b.name, provider)
    drop = _release_record(record, deferred=True, identity=b.identity)

    def tmux(*args, strip=True):
        answer = subprocess.check_output(
            ['tmux', '-S', b.rt.tmux_socket_path, *args], timeout=PANE_QUERY_S, stderr=subprocess.DEVNULL,
        ).decode('utf-8')
        return answer.strip() if strip else answer

    payload = dict(binding=b.identity, checkpoint=checkpoint, workspace=workspace,
                   frame=capture(tmux, b.rt.pane_id, retain_screen=retain_screen), schema_version=1)
    if guard_checkpoint is not None and guard_checkpoint != checkpoint:
        payload['guard_checkpoint'] = guard_checkpoint

    def finish():
        # Only the completed namespace teardown retires the old worker binding.
        atomic_write_json(path, payload)
        if drop is not None:
            drop()

    return finish


def _owned_record(dispatcher, agent_name: str, b) -> tuple[dict | None, Path | None]:
    """The checkpoint a binding's daemon record keeps, and the record once proven this binding's own.

    The record fences this binding's pane alone, and a replacement launch proves
    nothing about it: left behind it would block the next launch of the agent.
    One that names another binding is never touched, and refuses instead.
    """
    path = dispatcher._layout.agent_dir(agent_name) / 'hibernation.json'
    try:
        if path.is_symlink():
            raise workers.Blocked('checkpoint_invalid')
        saved = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError):
        raise workers.Blocked('checkpoint_invalid') from None
    if not isinstance(saved, dict):
        raise workers.Blocked('checkpoint_invalid')
    if saved.get('binding') != b.identity:
        raise workers.Blocked('checkpoint_owner_changed')
    checkpoint = saved.get('checkpoint')
    return (checkpoint if isinstance(checkpoint, dict) else None), path


def _release_record(record: Path | None, *, deferred: bool, identity: dict) -> Callable[[], None] | None:
    """Drop the daemon record now, or hand back what drops it once the pane is surely gone.

    What is handed back drops the record only while it still names this binding: a relaunch
    that wrote its own record in the meantime keeps it.
    """
    if record is None:
        return None
    # The same record lock the move rebind and worker saves take: a record drop
    # must not interleave with a transaction that is re-reading and rewriting
    # the exact file, or a deleted record would come back stale.
    guard = workers.checkpoint_guard_path(record)
    if not deferred:
        with file_lock(guard):
            record.unlink()
        return None

    def drop() -> None:
        with file_lock(guard):
            try:
                saved = json.loads(record.read_bytes())
            except (OSError, ValueError):
                return
            if isinstance(saved, dict) and saved.get('binding') == identity:
                record.unlink(missing_ok=True)

    return drop


def _pane_gone(socket: str, pane: str) -> bool:
    """True only when tmux proves the pane does not exist or is dead.

    For a caller that holds a pane id alone: a tmux that cannot be asked, or
    answers something unexpected, proves nothing, and the pane then counts as
    present so nothing is torn down on a guess.
    """
    if not _is_pane(pane) or not isinstance(socket, str) or not os.path.isabs(socket):
        return False
    panes = _panes(socket)
    return panes is not None and panes.get(pane, ('1', '', ''))[0] == '1'


def _panes(socket: str) -> dict | None:
    """The server's panes by id as ``(dead, agent, launch)``; ``{}`` when tmux reports no server.

    ``None`` when nothing is proven: tmux could not be run or failed for another
    reason, or its answer is not the listing that was asked for.
    """
    try:
        answer = subprocess.run(
            ['tmux', '-S', socket, 'list-panes', '-a', '-F', PANE_FIELDS],
            timeout=PANE_QUERY_S, capture_output=True, text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if answer.returncode != 0:
        return {} if NO_SERVER.search(str(answer.stderr or '')) else None
    panes: dict = {}
    for line in str(answer.stdout or '').splitlines():
        fields = line.split('|')
        if len(fields) != 4 or not _is_pane(fields[0]) or fields[1] not in ('0', '1'):
            return None
        panes[fields[0]] = (fields[1], fields[2], fields[3])
    return panes


def _is_pane(pane) -> bool:
    return isinstance(pane, str) and len(pane) > 1 and pane.startswith('%')


def _pane_absent(dispatcher, agent_name: str) -> bool:
    """True only when nothing names a live tmux pane of this agent's worker.

    A launch record without worker keys, or no launch record and no pane named
    by the runtime, releases the agent: no worker was started for it. Otherwise
    the pane must be named, its socket one absolute path the records agree on,
    and tmux itself must say the pane is not there. A deleted record, a tmux
    error or an unreadable answer never proves a worker gone.
    """
    layout = getattr(dispatcher, '_layout', None)
    registry = getattr(dispatcher, '_registry', None)
    if layout is None or registry is None:
        return False
    try:
        runtime = registry.get(agent_name)
        provider = str(getattr(registry.spec_for(agent_name), 'provider', '') or '').strip().lower()
    except Exception:
        return False
    if not provider:
        return True
    try:
        sidecar = json.loads((layout.ccb_dir / session_filename_for_agent(provider, agent_name)).read_bytes())
    except FileNotFoundError:
        sidecar = None
    except Exception:
        return False
    if sidecar is not None and not isinstance(sidecar, dict):
        return False
    if sidecar is not None and not any(key in sidecar for key in WORKER_RECORD_KEYS):
        return True
    pane = getattr(runtime, 'pane_id', None) if sidecar is None else sidecar.get('pane_id') or getattr(runtime, 'pane_id', None)
    sockets = {value for value in (getattr(runtime, 'tmux_socket_path', None),) if value}
    if sidecar is not None and sidecar.get('tmux_socket_path'):
        sockets.add(sidecar['tmux_socket_path'])
    if not _is_pane(pane):
        return sidecar is None  # a worker was launched, but nothing names where
    socket = next(iter(sockets)) if len(sockets) == 1 else None
    if socket is None or not isinstance(socket, str) or not os.path.isabs(socket):
        return False  # no socket, or the records disagree on it
    panes = _panes(socket)
    if panes is None:
        return False
    state = panes.get(pane)
    if state is None:
        return True  # tmux listed its panes and this one is not among them
    dead, agent, _launch = state
    # A live pane is gone for this agent only when tmux says it is another agent's.
    return dead == '1' or (bool(agent) and agent != agent_name)


def _replaced_placeholder(dispatcher, agent_name: str, kind: str, placeholder: Callable[[str, str], bool],
                          *, native_takeover=False) -> bool:
    """A start's own placeholder sits where the pane of the agent's retired worker was.

    A graceful stop resets the agent and drops its checkpoint record once the namespace is gone,
    but keeps the launch record the next launch restores the history from, and that record names
    its pane by id alone. A server created since numbers its panes from the start, so the id may
    now be the start's placeholder; the start alone proves that, live and at the boundary.
    Nothing here trusts a pane tmux merely lists, a registry generation or a policy alone.
    """
    layout, registry = getattr(dispatcher, '_layout', None), getattr(dispatcher, '_registry', None)
    if layout is None or registry is None:
        return False
    try:
        provider = str(getattr(registry.spec_for(agent_name), 'provider', '') or '').strip().lower()
        runtime = registry.get(agent_name) if provider else None
        path = layout.ccb_dir / session_filename_for_agent(provider, agent_name) if provider else None
        record = None if path is None or path.is_symlink() else json.loads(path.read_bytes())
    except Exception:
        return False
    signature = 'omp_worker_signature' if kind == 'omp' else 'ccb_worker_signature'
    if not (provider and runtime is not None and isinstance(record, dict) and record.get('active') is not False
            and record.get('agent_name') == agent_name
            and str(record.get('provider') or '').strip().lower() == provider
            and record.get('ccb_project_id') == layout.project_id
            and isinstance(record.get('ccb_session_id'), str) and record['ccb_session_id'].strip()
            and _is_pane(record.get('pane_id')) and record.get(signature)
            and isinstance(record.get('tmux_socket_path'), str) and os.path.isabs(record['tmux_socket_path'])
            and not os.path.lexists(layout.agent_dir(agent_name) / 'hibernation.json')):
        return False
    retired = (runtime.state == AgentState.STOPPED and runtime.desired_state == 'stopped'
               and not any(getattr(runtime, field, None) for field in interactive_hibernation_restart.STOPPED_UNBOUND))
    if not retired and native_takeover and provider == 'omp':
        from agents.config_loader_runtime.residency_history import retired_omp_worker_stop

        retired = retired_omp_worker_stop(layout, agent_name, record, runtime.to_record())
    return retired and bool(placeholder(record['tmux_socket_path'], record['pane_id']))


def _reason(exc: Exception) -> str:
    """The worker's own reason code when it gave one; the exception's type otherwise."""
    if isinstance(exc, workers.Blocked):
        return str(exc)
    reason = getattr(exc, 'reason', None)
    return str(reason) if isinstance(reason, str) and reason else type(exc).__name__


__all__ = [
    'RESTING',
    'WORKER_NOT_SETTLED',
    'SettledWorker',
    'WorkerBusy',
    'WorkerWakeUnproven',
    'inspect',
    'launch_past_worker',
    'owned',
    'settle',
    'source_for',
]
