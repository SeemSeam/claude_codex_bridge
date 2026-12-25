"""Recovery-only authentication of the OMP pane worker supervision respawns in place.

Ordinary residency binds only a mounted, idle, healthy pane, so once a worker died with its
pane nothing binds the worker that takes it: the hibernation record stays the predecessor's and the
successor is refused for good. Supervision alone closes that gap, and only through this module:
before it respawns the pane it captures what the predecessor was (:func:`prepare`), and after the
respawn it proves the successor against that capture (:func:`verify`). Nothing is derived from a
socket that merely fails to answer, from the policy alone or from a generic restart. The predecessor
must actually be gone, the successor must be the pristine childless worker of the same launch in the
same pane, and the record moves only under a compare-and-swap that finds it exactly as captured.
"""
from __future__ import annotations

from dataclasses import dataclass
import subprocess

from storage.atomic import atomic_write_json
from storage.locks import file_lock

from .workers import Blocked, Binding, WorkerSlot, _read, _same_binding, checkpoint_guard_path, require

RECORD = 'hibernation.json'
# What a same-pane replacement alone changes in a binding identity: the worker itself, and the authority
# epoch supervision's re-attach stamps when it moves that authority. Everything else is the predecessor's.
REPLACED = frozenset({'owner', 'born_at', 'binding', 'runtime'})
KEYS = ('session_id', 'session_path', 'leaf_id')


@dataclass(frozen=True)
class RecoveryIntent:
    """What supervision captured of one OMP pane worker before it respawned the pane in place.

    ``binding`` is the predecessor's whole identity, as a binding of its pane computes it, and ``owner``
    its worker by PID and kernel birth where a record named the birth. ``record`` is the complete sealed
    record, or ``None`` when the pane died holding none: none is made for it. ``target`` is what the
    successor's first launch may open by the ordinary rule of its binding: the exact prior session, ``{}`
    for a launch that restores none, or ``None`` when nothing can be proven and for a sealed sleep.
    """

    agent: str
    binding: dict
    owner: tuple[int, int | None]
    record: dict | None
    target: dict | None

    @property
    def resume(self) -> str | None:
        """The exact native session path the successor's own launch must restore; ``None`` binds none."""
        return self.target['session_path'] if self.target else None


def prepare(dispatcher, runtime, session) -> RecoveryIntent | None:
    """Capture the predecessor of a same-pane respawn, or answer that there is nothing to transfer.

    Supervision calls this with the runtime and the provider session of the pane it is about to
    respawn. ``None`` leaves the generic recovery untouched: the agent is no OMP worker pane of this
    daemon, its pane is not dead, its worker still runs, or its record is neither a sealed sleep nor
    truly absent. An intent is returned only once the session is bound to the childless replacement
    of the pane's command, so the successor holds nothing until a checkpoint is imported into it.
    """
    try:
        intent = _capture(dispatcher, runtime)
    except (Blocked, OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
        return None
    try:
        session.recover_cold(intent.resume)
    except ValueError:
        return None
    return intent


def arm(session, intent) -> None:
    """Bind the session to the childless replacement again, for a respawn supervision makes while it
    still holds this intent."""
    session.recover_cold(intent.resume)


def verify(dispatcher, refreshed, intent) -> None:
    """Prove the respawned worker against the capture, and move the sealed record to it.

    ``ConnectionError`` means the successor's control endpoint is not answering yet: supervision
    retries without another respawn. Every other refusal is :class:`~.workers.Blocked`, fatal for the
    attempt: the predecessor is not gone, the successor is not the pristine worker of the same launch
    and pane, its launch restores another session than the one captured, the durable history no longer
    revalidates, or the record is no longer exactly as captured. A sealed sleep is transferred here, by
    importing its checkpoint into the successor and re-binding the unchanged record to it; a pane that
    died holding no record ends with none.
    """
    name = intent.agent
    live = dispatcher._registry.get(name)
    require(live is not None and refreshed is not None and refreshed.agent_name == name
            and _same_binding(live, refreshed), 'recovery_superseded')
    require(not _alive(*intent.owner), 'owner_alive')
    try:
        b = Binding.for_recovery(dispatcher, name, intent)
    except (OSError, subprocess.SubprocessError) as exc:  # no successor process of the pane to speak of
        raise Blocked(type(exc).__name__) from exc
    require(all(b.identity[key] == value for key, value in intent.binding.items() if key not in REPLACED)
            and b.identity['binding'] == b.identity['runtime']
            and b.identity['binding'] in (intent.binding['binding'], intent.binding['binding'] + 1),
            'recovery_mismatch')
    path = dispatcher._layout.agent_dir(name) / RECORD
    if intent.record is None:
        _loss(b, intent, path)
    else:
        _transfer(dispatcher, b, intent, path)


def _capture(dispatcher, runtime) -> RecoveryIntent:
    name = runtime.agent_name
    require(_same_binding(dispatcher._registry.get(name), runtime), 'runtime_changed')
    b = Binding.of_dead_pane(dispatcher, name)
    path = dispatcher._layout.agent_dir(name) / RECORD
    if _absent(path):
        # A resident child was lost with the pane: nothing was sealed, so nothing is made. What the successor
        # must restore is the session the pane had, by the same rule its first launch is held to.
        require(not _alive(b.pid, None), 'owner_alive')
        return RecoveryIntent(agent=name, binding=dict(b.identity), owner=(b.pid, None), record=None,
                              target=b.first_launch())
    record = _read(path)
    require(isinstance(record, dict) and record.get('phase') == 'hibernated', 'checkpoint_not_sealed')
    identity, cp = record.get('binding'), record.get('checkpoint')
    require(isinstance(identity, dict) and type(identity.get('born_at')) is int and isinstance(cp, dict)
            and all(isinstance(cp.get(key), str) and cp[key] for key in KEYS), 'checkpoint_invalid')
    # The record is the predecessor's whole identity, down to the dead pane's own process, which is actually gone.
    binding = dict(b.identity, born_at=identity['born_at'])
    require(identity == binding, 'checkpoint_owner_changed')
    require(not _alive(b.pid, identity['born_at']), 'owner_alive')
    return RecoveryIntent(agent=name, binding=binding, owner=(b.pid, identity['born_at']), record=record, target=None)


def _absent(path) -> bool:
    """Whether no record is there at all: one that is there but cannot be read is not absent."""
    try:
        _read(path)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return False


def _alive(pid, born) -> bool:
    """Whether the worker ``pid`` still runs. No process, or a dead one, holding the PID means it does not, and
    a PID reused since is not it when the kernel birth is known; without a birth any process there is taken
    for the predecessor itself."""
    from provider_backends.omp.worker import process
    try:
        started = process(pid)[1]
    except (OSError, IndexError, ValueError):
        return False
    return born is None or started == born


def _ask(request):
    """One authenticated request to the successor. Only an endpoint not answering yet is retryable, as
    ``ConnectionError``; a refusal the worker answers is fatal, like every other failed proof."""
    try:
        return request()
    except (ConnectionRefusedError, FileNotFoundError, TimeoutError) as exc:
        raise ConnectionError('worker_starting') from exc
    except (OSError, ValueError) as exc:
        raise Blocked(str(exc) or type(exc).__name__) from None


def _childless(answer) -> bool:
    return answer.get('child') is None and answer.get('born') is None


def _transfer(dispatcher, b, intent, path) -> None:
    """A sealed sleep: import its checkpoint into the pristine successor, then move the record to it."""
    cp = intent.record['checkpoint']
    status = _ask(lambda: b.call('status'))
    require(_childless(status) and status.get('phase') in ('cold', 'hibernated'), 'successor_not_pristine')
    if status['phase'] == 'cold':
        _ask(lambda: b.call('import_checkpoint', checkpoint=cp))
        status = _ask(lambda: b.call('status'))
    # A hibernated worker without a child is one an earlier import reached whose answer was lost: the identical
    # import is never sent twice, and what it holds is asked instead.
    require(status.get('phase') == 'hibernated' and _childless(status), 'import_unconfirmed')
    _ask(lambda: WorkerSlot._held(b, cp))
    try:
        require(b.checkpoint(cp) == cp, 'history_changed')
    except (OSError, ValueError):
        raise Blocked('history_changed') from None
    moved = dict(intent.record, binding=b.identity)
    with dispatcher._chain_transition_lock, file_lock(checkpoint_guard_path(path)):
        try:
            current = _read(path)
        except (OSError, ValueError):
            raise Blocked('record_changed') from None
        # Compare-and-swap under the same guard every record writer takes: only the record exactly as captured
        # moves, to this very successor alone, and nothing else is replaced.
        require(current == intent.record or current == moved, 'record_changed')
        if current != moved:
            atomic_write_json(path, moved)


def _loss(b, intent, path) -> None:
    """A resident child was lost and no record was left: none is made, imported or adopted. The successor is
    proven the pristine childless launch of exactly the session the predecessor had."""
    require(_absent(path), 'record_conflict')
    require(intent.target is not None, 'history_without_checkpoint')
    status = _ask(lambda: b.call('status'))
    require(_childless(status) and status.get('phase') == 'cold', 'successor_not_pristine')
    # The worker's own command, not the sidecar alone, is what restores; the sidecar must still name the same.
    require(_ask(b.bound) == (intent.resume, True) and b.first_launch() == intent.target, 'resume_mismatch')
