"""The narrow same-supervisor authorization transition behind a dynamic pane move.

A dynamic layout move relabels a live pane into another window. The registry
records that relocation as a new authority epoch, while the daemon checkpoint
record (``hibernation.json``) still names the previous epoch, so the next wake
or sleep of the untouched, healthy supervisor is refused with
``checkpoint_owner_changed`` — permanently, because nothing else may rewrite a
record it does not own.

This module authorizes exactly that relocation and nothing else:

- before any registry mutation — and, consumed as an admission decision by the
  reload transaction, before any physical mutation — the managed or worker
  binding is authenticated and the exact daemon record is captured, so the
  supervisor is proven to be the one the record names. A record of another
  binding, one that is corrupt, symlinked or otherwise unproven is a refusal,
  not advisory evidence: the move never publishes an authority above it;
- the destination window name **and id** are measured from tmux itself, and a
  destination that disagrees with the planned move evidence refuses the whole
  transaction rather than publishing an authority that names a window the pane
  is not in;
- after the registry mutation, only the record's paired generation fields
  (``binding`` and ``runtime``) are advanced, and only to the generations the
  authorized location change produced; ``phase``, ``checkpoint``,
  ``previous`` and the native history they name are preserved exactly;
- every read-modify-write of the record runs under the checkpoint writer lock
  that the other cooperating writers — worker saves, adoption, lifecycle
  record drops — also take, and the exact record is revalidated immediately
  before it is rewritten, so a concurrent writer still refuses instead of
  being overwritten;
- compensation is compare-guarded too: only an exact transaction-owned
  successor is restored to the captured predecessor. A record a concurrent
  writer replaced in the meantime — or one that is missing, corrupt or
  unreadable — is preserved and reported, never overwritten.

Grants and observations of the former authority are retired structurally when
the reload transaction publishes the target graph, which replaces the
dispatcher and its residency coordinator in one step.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

from storage.atomic import atomic_write_json
from storage.locks import file_lock

from .services.dispatcher_runtime.residency_runtime import managed, workers
from .services.dispatcher_runtime.residency_runtime.workers import (
    CHECKPOINT_PHASES,
    Blocked,
    checkpoint_guard_path,
    require,
)

# What a moved pane answers about its destination: window id, window name, the
# logical @ccb_window the move relabeled, and tmux's own dead flag.
MOVE_PANE_FIELDS = '#{window_id}|#{window_name}|#{@ccb_window}|#{pane_dead}'
MOVE_PANE_QUERY_S = 2


@dataclass(frozen=True)
class MovedCheckpointTransition:
    """The proven predecessor: the exact record this binding owns, and where it lives."""

    agent_name: str
    path: Path
    saved: dict
    identity: dict
    family: str = 'managed'


def _binding(source, agent_name):
    """The authenticated managed binding; a module attribute so tests can prove without a live pane."""
    return managed.Binding(source, agent_name)


def _omp_binding(source, agent_name):
    """The authenticated OMP worker binding; the same seam for the worker family."""
    return workers.Binding(source, agent_name)


def _selected_family(source, agent_name) -> str | None:
    """Which residency family has this pane, or ``None`` when neither selects it."""
    if managed.selected(source, agent_name):
        return 'managed'
    if workers.selected(source, agent_name):
        return 'omp'
    return None


def binding_source(graph, registry) -> SimpleNamespace:
    """What ``managed.Binding`` authenticates against: the graph's own registry authority."""
    return SimpleNamespace(_layout=registry._layout, _registry=registry,
                           _config=getattr(graph, 'config', None))


def _read_record(path: Path) -> dict:
    require(not path.is_symlink(), 'binding_symlink')
    return json.loads(path.read_bytes())


def measure_moved_pane(socket_path, pane_id) -> dict[str, str] | None:
    """The destination window as tmux itself reports it; anything else proves nothing."""
    if not (isinstance(socket_path, str) and os.path.isabs(socket_path)):
        return None
    pane_text = str(pane_id or '').strip()
    if not pane_text.startswith('%'):
        return None
    try:
        answer = subprocess.run(
            ['tmux', '-S', socket_path, 'display-message', '-p', '-t', pane_text, '-F', MOVE_PANE_FIELDS],
            timeout=MOVE_PANE_QUERY_S, capture_output=True, text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if answer.returncode != 0:
        return None
    fields = str(answer.stdout or '').rstrip('\n').split('|')
    if len(fields) != 4 or not fields[0].startswith('@') or fields[3] != '0':
        return None
    window_id, window_name, ccb_window, _dead = fields
    return {'window_id': window_id, 'window_name': window_name, 'ccb_window': ccb_window}


def _residency_capable(source, agent_name) -> bool:
    """Whether this agent's provider could ever hold a worker checkpoint pair.

    An agent whose provider has no residency at all cannot leave a record a
    later wake would compare, so its stale record is inert and its pane moves
    as an ordinary pane. When the provider itself cannot be read, nothing
    proves the record inert.
    """
    try:
        provider = str(source._registry.spec_for(agent_name).provider or '')
    except Exception:
        return True
    return provider == 'omp' or managed.supported(provider)


def _capture_ordinary(source, agent_name, layout) -> tuple[None, dict]:
    """Not selected by either residency family: ordinary, unless a record would be stranded."""
    path = layout.agent_dir(agent_name) / 'hibernation.json'
    try:
        record = _read_record(path)
    except FileNotFoundError:
        return None, {'state': 'not_selected', 'record': 'absent'}
    except (Blocked, OSError, ValueError):
        record = None
    present = 'present' if isinstance(record, dict) else 'unusable'
    if _residency_capable(source, agent_name):
        # A residency-capable agent keeps a record its next wake compares
        # against the authority this move would advance. Moving the pane
        # without proving that record's owner strands the pair, so the move
        # refuses before it mutates anything.
        return None, {'state': 'checkpoint_owner_unproven', 'record': present}
    return None, {'state': 'not_selected', 'record': present, 'record_inert': True}


def capture_moved_checkpoint(source, agent_name, *, layout) -> tuple[MovedCheckpointTransition | None, dict]:
    """Authenticate the record a moved supervisor owns, before the move mutates any authority.

    Returns ``(None, evidence)`` for every state the transaction must not touch:
    ``checkpoint_owner_changed``, ``checkpoint_invalid``, ``binding_unproven`` and
    ``checkpoint_owner_unproven`` are refusals the admission gate blocks on before
    any physical mutation. Only ``captured`` returns a transition; ``no_record``
    and ``not_selected`` allow the move without manufacturing a record.
    """
    family = _selected_family(source, agent_name)
    if family is None:
        return _capture_ordinary(source, agent_name, layout)
    try:
        b = (_omp_binding if family == 'omp' else _binding)(source, agent_name)
    except Exception as exc:
        return None, {'state': 'binding_unproven', 'family': family, 'reason': _reason(exc)}
    path = layout.agent_dir(agent_name) / 'hibernation.json'
    try:
        saved = _read_record(path)
    except FileNotFoundError:
        # No record: there is nothing to carry across, and none may be manufactured.
        return None, {'state': 'no_record', 'family': family}
    except (Blocked, OSError, ValueError):
        # A symlinked record raises Blocked('binding_symlink'); a corrupt one raises ValueError.
        return None, {'state': 'checkpoint_invalid', 'family': family}
    if not isinstance(saved, dict) or not isinstance(saved.get('binding'), dict):
        return None, {'state': 'checkpoint_invalid', 'family': family}
    if saved.get('phase') not in CHECKPOINT_PHASES:
        return None, {'state': 'checkpoint_invalid', 'family': family}
    if saved['binding'] != b.identity:
        # A record of another binding is never touched: its refusal stays exactly as it was.
        return None, {'state': 'checkpoint_owner_changed', 'family': family}
    return (MovedCheckpointTransition(agent_name=agent_name, path=path, saved=saved, identity=b.identity,
                                      family=family),
            {'state': 'captured', 'family': family, 'launch': str(b.identity.get('launch') or ''),
             'pane': str(b.identity.get('pane') or ''), 'epoch': int(b.identity.get('binding') or 0)})


def authorize_moved_runtime_change(before, after, *, pane_id: str, window_name: str, window_id: str | None) -> None:
    """Only the measured destination and the paired epoch may differ; any other change refuses."""
    require(before.pane_id == pane_id and after.pane_id == pane_id, 'move_pane_changed')
    require(after.tmux_window_name == window_name, 'move_destination_mismatch')
    if window_id is not None:
        require(after.tmux_window_id == window_id, 'move_destination_mismatch')
    epoch = before.binding_generation
    require(before.runtime_generation == epoch and epoch > 0, 'move_epoch_not_paired')
    require(after.binding_generation == after.runtime_generation == epoch + 1, 'move_epoch_not_paired')
    require(before.daemon_generation == after.daemon_generation, 'move_daemon_changed')
    require(before.runtime_pid == after.runtime_pid and before.pid == after.pid, 'move_owner_changed')
    expected = replace(
        before,
        tmux_window_name=window_name,
        tmux_window_id=window_id if window_id is not None else after.tmux_window_id,
        binding_generation=epoch + 1,
        runtime_generation=epoch + 1,
        started_at=after.started_at,
        last_seen_at=after.last_seen_at,
    )
    require(expected == after, 'move_identity_changed')


def expected_moved_successor(saved: dict, *, generations: tuple[int, int] | None = None) -> dict | None:
    """The exact successor a move may write: the predecessor with only the paired epochs advanced.

    ``generations`` pins the epochs when the transaction knows them; without it
    the successor is derived structurally as exactly one epoch past the captured
    pair, which is the only advance ``authorize_moved_runtime_change`` permits.
    """
    binding = saved.get('binding')
    if not isinstance(binding, dict):
        return None
    if generations is not None:
        new_binding, new_runtime = generations
    else:
        epoch = binding.get('binding')
        if not isinstance(epoch, int) or binding.get('runtime') != epoch:
            return None
        new_binding = new_runtime = epoch + 1
    if not isinstance(new_binding, int) or not isinstance(new_runtime, int):
        return None
    return dict(saved, binding=dict(binding, binding=new_binding, runtime=new_runtime))


def rebind_moved_checkpoint(transition: MovedCheckpointTransition, *, binding_generation: int,
                            runtime_generation: int, pane_id: str, socket_path,
                            journal=None) -> dict:
    """Advance only the proven record's paired generation fields; everything else is preserved.

    The whole read-compare-write runs under the checkpoint writer lock the other
    writers share, and the exact record is revalidated immediately before it is
    rewritten: a record that no longer names this binding is left alone and
    refuses as before. The intended successor is journaled before the write and
    verified by re-reading after it, so compensation can later tell this
    transaction's own replacement from a concurrent one.
    """
    with file_lock(checkpoint_guard_path(transition.path)):
        current = _read_record(transition.path)
        require(current == transition.saved, 'checkpoint_owner_changed')
        identity = dict(current['binding'])
        require(identity.get('pane') == pane_id and identity.get('socket') == str(socket_path or ''),
                'checkpoint_owner_changed')
        successor = expected_moved_successor(
            current, generations=(int(binding_generation), int(runtime_generation)))
        require(successor is not None, 'checkpoint_invalid')
        if journal is not None:
            journal.journal_checkpoint_successor(transition.agent_name, successor)
            journal.mark_checkpoint_attempted(transition.agent_name)
        atomic_write_json(transition.path, successor)
        verify = _read_record(transition.path)
        require(verify == successor, 'checkpoint_write_unverified')
        if journal is not None:
            journal.mark_checkpoint_verified(transition.agent_name)
        return successor


def restore_moved_checkpoint(transition: MovedCheckpointTransition, *, expected: dict | None = None) -> str:
    """Restore the captured predecessor only when the record is still this transaction's own.

    Returns one of ``restored``, ``unchanged``, ``conflict``, ``missing``,
    ``unreadable`` or ``unverified``. A record a concurrent writer replaced is
    preserved and reported, never overwritten.
    """
    if expected is None:
        expected = expected_moved_successor(transition.saved)
    with file_lock(checkpoint_guard_path(transition.path)):
        try:
            current = _read_record(transition.path)
        except FileNotFoundError:
            return 'missing'
        except (Blocked, OSError, ValueError):
            return 'unreadable'
        if current == transition.saved:
            return 'unchanged'
        if expected is None or current != expected:
            return 'conflict'
        atomic_write_json(transition.path, transition.saved)
        try:
            verify = _read_record(transition.path)
        except (Blocked, OSError, ValueError):
            return 'unverified'
        return 'restored' if verify == transition.saved else 'unverified'


def compensate_moved_checkpoint(transition: MovedCheckpointTransition | None) -> str:
    """Legacy single-transition compensation: restore only an exact own successor."""
    if transition is None:
        return 'skipped'
    return restore_moved_checkpoint(transition)


def dispatcher_transition_lock(app):
    """The live dispatcher's transition lock, so no wake, sleep or claim lands mid-move.

    A graph that cannot be asked for its dispatcher simply runs without the lock, as every
    reload move did before this transition existed.
    """
    try:
        dispatcher = app.current_service_graph().dispatcher
    except Exception:
        return nullcontext()
    return getattr(dispatcher, '_chain_transition_lock', None) or nullcontext()


def _reason(exc: Exception) -> str:
    """The worker's own reason code when it gave one; the exception's type otherwise."""
    if isinstance(exc, Blocked):
        return str(exc)
    reason = getattr(exc, 'reason', None)
    return str(reason) if isinstance(reason, str) and reason else type(exc).__name__


__all__ = [
    'MovedCheckpointTransition',
    'authorize_moved_runtime_change',
    'binding_source',
    'capture_moved_checkpoint',
    'compensate_moved_checkpoint',
    'dispatcher_transition_lock',
    'expected_moved_successor',
    'measure_moved_pane',
    'rebind_moved_checkpoint',
    'restore_moved_checkpoint',
]
