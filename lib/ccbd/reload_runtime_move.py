from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path

from storage.atomic import atomic_write_json

from ccbd.reload_runtime_move_checkpoint import (
    MovedCheckpointTransition,
    authorize_moved_runtime_change,
    binding_source,
    capture_moved_checkpoint,
    dispatcher_transition_lock,
    measure_moved_pane,
    rebind_moved_checkpoint,
    restore_moved_checkpoint,
)
from ccbd.reload_runtime_mount_models import AdditiveRuntimeMountResult, blocked_mount_result, moved_result
from ccbd.services.dispatcher_runtime.residency_runtime.workers import Blocked

# Capture evidence states that refuse the whole move before anything is mutated.
_REFUSAL_STATES = frozenset({
    'checkpoint_owner_changed', 'checkpoint_invalid', 'binding_unproven', 'checkpoint_owner_unproven',
})

# The ownership fields old authority, persisted authority and target predecessor
# must agree on before any move mutates them: exactly the fields the move pairs
# across the checkpoint record, and nothing that may drift benignly (claim
# state, seen timestamps) between a graph load and the transaction.
_RUNTIME_OWNERSHIP_FIELDS = (
    'pane_id', 'active_pane_id', 'tmux_socket_name', 'tmux_socket_path', 'tmux_window_name', 'tmux_window_id',
    'window_id', 'workspace_epoch', 'session_id', 'session_ref', 'runtime_ref', 'pid', 'runtime_pid',
    'binding_generation', 'runtime_generation', 'daemon_generation', 'project_id',
)


def _read_runtime_record(path: Path) -> dict:
    if path.is_symlink():
        raise Blocked('runtime_record_symlink')
    return json.loads(path.read_bytes())


def _read_persisted_runtime(layout, agent_name: str) -> dict | None:
    """The persisted authority record exactly as it stands on disk, or ``None`` when absent."""
    path = layout.agent_runtime_path(agent_name)
    if not path.exists():
        return None
    record = _read_runtime_record(path)
    return record if isinstance(record, dict) else None


def restore_moved_runtime_record(layout, agent_name: str, predecessor_record: dict | None,
                                 *, expected: tuple = ()) -> str:
    """Restore the persisted predecessor only when the record is still this transaction's own.

    Comparisons use the persistence-level representation (``to_record()``), so a
    field the dataclass compares unequal-free (``dispatch_idle_since``) cannot
    hide a real replacement, and a concurrent writer's record is preserved and
    reported instead of being overwritten. Returns ``restored``, ``unchanged``,
    ``conflict``, ``missing``, ``unreadable`` or ``unverified``.
    """
    path = layout.agent_runtime_path(agent_name)
    if predecessor_record is None:
        # Nothing was persisted before the transaction; the move may not
        # manufacture a record, and one that appeared is not ours to remove.
        if path.exists() or path.is_symlink():
            return 'conflict'
        return 'unchanged'
    try:
        current = _read_runtime_record(path)
    except FileNotFoundError:
        return 'missing'
    except (Blocked, OSError, ValueError):
        return 'unreadable'
    if current == predecessor_record:
        return 'unchanged'
    if not any(current == candidate for candidate in expected if candidate is not None):
        return 'conflict'
    atomic_write_json(path, predecessor_record)
    try:
        verify = _read_runtime_record(path)
    except (Blocked, OSError, ValueError):
        return 'unverified'
    return 'restored' if verify == predecessor_record else 'unverified'


def _authority_disagreement(old_runtime, persisted_record: dict | None, target_runtime) -> list[str]:
    """Ownership fields on which old authority, persisted record and target predecessor disagree."""
    fields: list[str] = []
    for name in _RUNTIME_OWNERSHIP_FIELDS:
        old_value = getattr(old_runtime, name, None)
        if persisted_record is not None and persisted_record.get(name) != old_value:
            fields.append(name)
            continue
        if target_runtime is not None and getattr(target_runtime, name, None) != old_value:
            fields.append(name)
    return fields


@dataclass
class _RuntimeWrite:
    agent_name: str
    predecessor: dict | None = None
    expected: dict | None = None
    successor: dict | None = None
    attempted: bool = False
    conflict: str | None = None


@dataclass
class _CheckpointWrite:
    transition: MovedCheckpointTransition
    successor: dict | None = None
    attempted: bool = False
    verified: bool = False


@dataclass
class MoveAuthorityJournal:
    """The move transaction's private ledger of every persisted authority write it owns.

    Prepared from the old and target graph before anything is mutated, it
    records the exact persisted predecessor of every moved agent, the captured
    checkpoint transitions, and — only once a write is this transaction's own —
    its exact expected successor. ``rollback()`` restores a predecessor only
    when the record on disk still equals the journaled successor, so a
    concurrent replacement is preserved and reported, never overwritten.
    ``commit()`` never undoes anything; it only confirms ownership. Both are
    idempotent, never raise, and report reason codes only — never record bodies.
    """

    layout: object
    moved_agents: tuple[str, ...] = ()
    _runtime: dict[str, _RuntimeWrite] = field(default_factory=dict)
    _checkpoint: dict[str, _CheckpointWrite] = field(default_factory=dict)
    _order: list[str] = field(default_factory=list)
    _admission: dict[str, dict] = field(default_factory=dict)
    _refusals: dict[str, dict] = field(default_factory=dict)

    # --- recording ---------------------------------------------------------------- them

    def journal_admission(self, agent_name: str, evidence: dict) -> None:
        self._admission[agent_name] = dict(evidence)

    def record_refusal(self, agent_name: str, evidence: dict) -> None:
        self.journal_admission(agent_name, evidence)
        self._refusals[agent_name] = dict(evidence)

    def journal_runtime_predecessor(self, agent_name: str, predecessor: dict | None) -> None:
        self._runtime.setdefault(agent_name, _RuntimeWrite(agent_name)).predecessor = predecessor

    def journal_runtime_attempt(self, agent_name: str) -> None:
        entry = self._runtime.setdefault(agent_name, _RuntimeWrite(agent_name))
        entry.attempted = True
        if agent_name not in self._order:
            self._order.append(agent_name)

    def discard_runtime_attempt(self, agent_name: str) -> None:
        """The mutation left the exact predecessor: nothing was written, nothing is owned."""
        entry = self._runtime.get(agent_name)
        if entry is not None:
            entry.attempted = False

    def journal_runtime_successor(self, agent_name: str, updated) -> None:
        entry = self._runtime.setdefault(agent_name, _RuntimeWrite(agent_name))
        entry.attempted = True
        if agent_name not in self._order:
            self._order.append(agent_name)
        entry.expected = updated.to_record()
        try:
            persisted = _read_persisted_runtime(self.layout, agent_name)
        except (Blocked, OSError, ValueError):
            persisted = None
        if persisted == entry.expected:
            entry.successor = persisted
        else:
            entry.conflict = 'runtime_write_conflict'

    def journal_checkpoint(self, transition: MovedCheckpointTransition | None) -> None:
        if transition is not None:
            self._checkpoint.setdefault(transition.agent_name,
                                        _CheckpointWrite(transition=transition))

    def journal_checkpoint_successor(self, agent_name: str, successor: dict) -> None:
        entry = self._checkpoint.get(agent_name)
        if entry is not None:
            entry.successor = successor

    def mark_checkpoint_attempted(self, agent_name: str) -> None:
        entry = self._checkpoint.get(agent_name)
        if entry is not None:
            entry.attempted = True

    def mark_checkpoint_verified(self, agent_name: str) -> None:
        entry = self._checkpoint.get(agent_name)
        if entry is not None:
            entry.verified = True

    # --- outcomes ---------------------------------------------------------------------

    @property
    def refusals(self) -> dict[str, dict]:
        return dict(self._refusals)

    @property
    def admission(self) -> dict[str, dict]:
        return dict(self._admission)

    def blocked_result(self, requested_agents: tuple[str, ...] | None = None) -> AdditiveRuntimeMountResult | None:
        """The refusal to abort the move with before any physical mutation, or ``None``."""
        if not self._refusals:
            return None
        first = next(iter(self._refusals.values()))
        reason = str(first.get('reason') or first.get('state') or 'checkpoint_move_refused')
        return blocked_mount_result(
            'checkpoint_move_refused', reason,
            {'checkpoint_move': dict(self._admission)},
            requested_agents=requested_agents if requested_agents is not None else self.moved_agents,
        )

    def rollback(self) -> dict:
        """Compare-guarded undo of every write this transaction owns; concurrent writes survive."""
        report = self._report('restored')
        actions: list[str] = report['actions']
        conflicts: list[str] = report['conflicts']
        errors: list[str] = report['errors']
        restored: list[str] = report['restored_agents']
        for agent_name in reversed(self._order):
            states = report['agents'][agent_name]
            owned_restored = True
            runtime_entry = self._runtime.get(agent_name)
            if runtime_entry is not None and runtime_entry.attempted:
                state = self._restore_runtime(agent_name, runtime_entry)
                states['runtime'] = state
                if state in ('restored', 'unchanged'):
                    actions.append(f'runtime_{state}:{agent_name}')
                elif state in ('missing', 'unreadable', 'unverified'):
                    errors.append(f'runtime_restore_{state}:{agent_name}')
                    owned_restored = False
                else:
                    conflicts.append(f'runtime_restore_conflict:{agent_name}')
                    owned_restored = False
            checkpoint_entry = self._checkpoint.get(agent_name)
            if checkpoint_entry is not None and checkpoint_entry.attempted:
                state = restore_moved_checkpoint(
                    checkpoint_entry.transition,
                    expected=checkpoint_entry.successor,
                )
                states['checkpoint'] = state
                if state in ('restored', 'unchanged'):
                    actions.append(f'checkpoint_{state}:{agent_name}')
                elif state in ('missing', 'unreadable', 'unverified'):
                    errors.append(f'checkpoint_restore_{state}:{agent_name}')
                    owned_restored = False
                else:
                    conflicts.append(f'checkpoint_restore_conflict:{agent_name}')
                    owned_restored = False
            if states and owned_restored:
                restored.append(agent_name)
        return self._finalize(report, actions, conflicts, errors, restored)

    def commit(self) -> dict:
        """Confirm ownership of every journaled write; never undoes anything."""
        report = self._report('committed')
        actions: list[str] = report['actions']
        conflicts: list[str] = report['conflicts']
        errors: list[str] = report['errors']
        restored: list[str] = report['restored_agents']
        for agent_name in self._order:
            runtime_entry = self._runtime.get(agent_name)
            if runtime_entry is not None and runtime_entry.attempted:
                state = self._verify_runtime(agent_name, runtime_entry)
                report['agents'][agent_name]['runtime'] = state
                if state in ('confirmed',):
                    actions.append(f'runtime_confirmed:{agent_name}')
                    restored.append(agent_name)
                elif state in ('unreadable', 'unverified'):
                    errors.append(f'runtime_confirm_{state}:{agent_name}')
                else:
                    conflicts.append(f'runtime_confirm_conflict:{agent_name}')
            checkpoint_entry = self._checkpoint.get(agent_name)
            if checkpoint_entry is not None and checkpoint_entry.attempted:
                state = self._verify_checkpoint(checkpoint_entry)
                report['agents'][agent_name]['checkpoint'] = state
                if state == 'confirmed':
                    actions.append(f'checkpoint_confirmed:{agent_name}')
                elif state in ('unreadable', 'unverified'):
                    errors.append(f'checkpoint_confirm_{state}:{agent_name}')
                else:
                    conflicts.append(f'checkpoint_confirm_conflict:{agent_name}')
        return self._finalize(report, actions, conflicts, errors, restored)

    # --- internals --------------------------------------------------------------------

    def _restore_runtime(self, agent_name: str, entry: _RuntimeWrite) -> str:
        expected = tuple(candidate for candidate in (entry.successor, entry.expected) if candidate is not None)
        try:
            return restore_moved_runtime_record(
                self.layout, agent_name, entry.predecessor, expected=expected)
        except (Blocked, OSError, ValueError):
            return 'unreadable'

    def _verify_runtime(self, agent_name: str, entry: _RuntimeWrite) -> str:
        expected = entry.successor or entry.expected
        if expected is None:
            return 'unverified'
        try:
            current = _read_persisted_runtime(self.layout, agent_name)
        except (Blocked, OSError, ValueError):
            return 'unreadable'
        return 'confirmed' if current == expected else 'conflict'

    def _verify_checkpoint(self, entry: _CheckpointWrite) -> str:
        expected = entry.successor
        if expected is None:
            return 'unverified'
        try:
            path = entry.transition.path
            if path.is_symlink():
                return 'unreadable'
            current = json.loads(path.read_bytes())
        except (OSError, ValueError):
            return 'unreadable'
        return 'confirmed' if current == expected else 'conflict'

    def _report(self, default_status: str) -> dict:
        return {
            'attempted': bool(self._order),
            'complete': True,
            'actions': [],
            'conflicts': [],
            'errors': [],
            'restored_agents': [],
            'agents': {agent_name: {} for agent_name in self._order},
            'status': 'untouched' if not self._order else default_status,
        }

    def _finalize(self, report, actions, conflicts, errors, restored) -> dict:
        report['actions'] = actions
        report['conflicts'] = conflicts
        report['errors'] = errors
        report['restored_agents'] = tuple(dict.fromkeys(restored))
        report['complete'] = not conflicts and not errors
        if not report['attempted']:
            report['status'] = 'untouched'
        elif conflicts:
            report['status'] = 'conflict'
        elif errors:
            report['status'] = 'partial'
        report['restored_agents'] = list(report['restored_agents'])
        return report


def prepare_move_authority_journal(old_graph, target_graph, *, patch_result) -> MoveAuthorityJournal:
    """Admit every moved agent and journal its exact predecessors before anything is mutated.

    The returned journal is the transaction's own ledger: refusals surface
    through ``blocked_result()`` so the caller can abort before the namespace
    patch touches tmux; admitted agents have their persisted runtime record and
    captured checkpoint transition journaled for compare-guarded compensation.
    """
    moved_agents = tuple(sorted((getattr(patch_result, 'moved_agents', {}) or {}).keys()))
    runtime_service = getattr(target_graph, 'runtime_service', None)
    layout = getattr(runtime_service, '_layout', None)
    old_registry = getattr(old_graph, 'registry', None)
    target_registry = getattr(target_graph, 'registry', None)
    journal = MoveAuthorityJournal(layout=layout, moved_agents=moved_agents)
    if layout is None or old_registry is None:
        for agent_name in moved_agents:
            journal.record_refusal(agent_name, {'state': 'runtime_authority_missing'})
        return journal
    source = binding_source(target_graph if target_registry is not None else old_graph,
                            target_registry or old_registry)
    for agent_name in moved_agents:
        old_runtime = old_registry.get(agent_name)
        if old_runtime is None:
            journal.record_refusal(agent_name, {'state': 'runtime_authority_missing'})
            continue
        try:
            persisted = _read_persisted_runtime(layout, agent_name)
        except (Blocked, OSError, ValueError):
            journal.record_refusal(agent_name, {'state': 'runtime_predecessor_invalid'})
            continue
        disagreement = _authority_disagreement(
            old_runtime, persisted, target_registry.get(agent_name) if target_registry is not None else None)
        if disagreement:
            journal.record_refusal(agent_name, {'state': 'runtime_predecessor_disagrees', 'fields': disagreement})
            continue
        try:
            transition, evidence = capture_moved_checkpoint(source, agent_name, layout=layout)
        except Exception as exc:
            journal.record_refusal(agent_name, {'state': 'binding_unproven', 'reason': type(exc).__name__})
            continue
        journal.journal_admission(agent_name, evidence)
        if evidence.get('state') in _REFUSAL_STATES:
            journal.record_refusal(agent_name, evidence)
            continue
        journal.journal_runtime_predecessor(agent_name, persisted)
        journal.journal_checkpoint(transition)
    return journal


def preflight_moved_workers(old_graph, target_graph, *, patch_result) -> AdditiveRuntimeMountResult | None:
    """The move admission gate: ``None`` when every moved worker may move, a refusal otherwise.

    Consumed before any physical mutation. Ordinary panes — no checkpoint
    record — pass untouched; a foreign, corrupt, symlinked or otherwise unproven
    predecessor of a selected worker refuses the move.
    """
    return prepare_move_authority_journal(old_graph, target_graph, patch_result=patch_result).blocked_result()


def _refuse_unproven_predecessor(evidence: dict) -> None:
    state = evidence.get('state')
    if state not in _REFUSAL_STATES:
        return
    if state == 'binding_unproven':
        raise Blocked(str(evidence.get('reason') or 'binding_unproven'))
    raise Blocked(state)


def run_moved_agent_runtime_updates(app, graph, *, patch_result, authority_journal: MoveAuthorityJournal | None = None) -> AdditiveRuntimeMountResult:
    moved_agents = tuple(sorted((getattr(patch_result, 'moved_agents', {}) or {}).keys()))
    preserved_agents = tuple(sorted((getattr(patch_result, 'preserved_before', {}) or {}).keys()))
    if not moved_agents:
        return AdditiveRuntimeMountResult(
            status='noop',
            preserved_runtime_unchanged_agents=preserved_agents,
            diagnostics={
                'reason': 'no_moved_agent_panes',
                'graph_published': False,
                'lease_or_lifecycle_written': False,
                'config_watch_started': False,
                'cleanup_tmux_orphans': False,
            },
        )
    written: list[str] = []
    panes = dict(getattr(patch_result, 'moved_agents', {}) or {})
    windows = dict(getattr(patch_result, 'moved_agent_windows', {}) or {})
    runtime_service = getattr(graph, 'runtime_service', None)
    registry = getattr(graph, 'registry', None)
    if runtime_service is None or registry is None:
        return blocked_mount_result('runtime_service_missing', 'runtime move updates require a target runtime service', requested_agents=moved_agents)
    layout = runtime_service._layout
    # With a transaction journal every write is recorded and compensation is the
    # publication owner's decision; without one the call compensates itself, now
    # through the same compare-guarded rollback instead of blind restores.
    journal = authority_journal if authority_journal is not None else MoveAuthorityJournal(layout=layout, moved_agents=moved_agents)
    compensate = authority_journal is None
    # Every moved agent is authenticated, its foreign predecessor refused and its
    # destination measured from tmux before any registry authority is mutated, so
    # a refusal here leaves the transaction without any write. No wake, sleep,
    # claim or delivery may observe the half-moved pair: the live dispatcher
    # serializes every such transition behind this same lock.
    evidence: dict[str, object] = {}
    planned_window_ids = dict(getattr(patch_result, 'moved_agent_window_ids', None) or {})
    try:
        with dispatcher_transition_lock(app):
            prepared: list[tuple[str, object, str, str, MovedCheckpointTransition | None, dict]] = []
            for agent_name in moved_agents:
                runtime = registry.get(agent_name)
                if runtime is None:
                    return blocked_mount_result('runtime_authority_missing', f'cannot update moved agent without runtime authority: {agent_name}', requested_agents=moved_agents)
                window_name = str(windows.get(agent_name) or '').strip()
                pane_id = str(panes.get(agent_name) or '').strip()
                if not window_name or not pane_id:
                    return blocked_mount_result('move_evidence_missing', f'move evidence is incomplete for agent: {agent_name}', requested_agents=moved_agents)
                try:
                    persisted = _read_persisted_runtime(layout, agent_name)
                except (Blocked, OSError, ValueError):
                    raise Blocked('runtime_predecessor_invalid')
                transition, transition_evidence = capture_moved_checkpoint(
                    binding_source(graph, registry), agent_name, layout=layout)
                journal.journal_admission(agent_name, transition_evidence)
                evidence[agent_name] = {'checkpoint': dict(transition_evidence)}
                _refuse_unproven_predecessor(transition_evidence)
                measured = measure_moved_pane(runtime.tmux_socket_path, runtime.pane_id)
                if measured is None:
                    # A destination tmux that does not confirm the move proves nothing;
                    # an authority naming a window nobody measured is never published.
                    raise Blocked('move_destination_unmeasured')
                if (str(measured.get('ccb_window') or '') != window_name
                        or str(measured.get('window_name') or '') != window_name):
                    raise Blocked('move_destination_mismatch')
                planned_window_id = planned_window_ids.get(agent_name)
                if planned_window_id and str(measured.get('window_id') or '') != str(planned_window_id):
                    raise Blocked('move_destination_mismatch')
                journal.journal_runtime_predecessor(agent_name, persisted)
                journal.journal_checkpoint(transition)
                evidence[agent_name]['measured_window'] = str(measured.get('ccb_window') or '')
                prepared.append((agent_name, runtime, pane_id, window_name, transition, measured))
            for agent_name, runtime, pane_id, window_name, transition, measured in prepared:
                overrides = dict(pane_id=pane_id, active_pane_id=pane_id, tmux_window_name=window_name)
                overrides['tmux_window_id'] = measured.get('window_id') or None
                journal.journal_runtime_attempt(agent_name)
                updated = runtime_service.mutate_runtime_authority(runtime, **overrides)
                if updated == runtime:
                    journal.discard_runtime_attempt(agent_name)  # the predecessor stayed exact: nothing moved
                    continue
                written.append(agent_name)
                # The journal's own successor is the persisted record this write left
                # behind, taken while this transaction alone could have written it.
                journal.journal_runtime_successor(agent_name, updated)
                if transition is not None:
                    # Only a destination tmux itself confirmed may carry the record's
                    # authority across the epoch the registry just advanced to.
                    authorize_moved_runtime_change(
                        runtime, updated, pane_id=pane_id, window_name=window_name,
                        window_id=measured.get('window_id'),
                    )
                    rebind_moved_checkpoint(
                        transition,
                        binding_generation=updated.binding_generation,
                        runtime_generation=updated.runtime_generation,
                        pane_id=pane_id,
                        socket_path=updated.tmux_socket_path,
                        journal=journal,
                    )
                    evidence[agent_name]['checkpoint'] = {'state': 'rebound'}
    except Blocked as exc:
        if compensate:
            journal.rollback()
        return blocked_mount_result(
            'checkpoint_move_refused', str(exc),
            {'checkpoint_move': evidence}, requested_agents=moved_agents,
        )
    except BaseException:
        if compensate:
            journal.rollback()
        raise
    return moved_result(
        requested_agents=moved_agents,
        moved_agents=moved_agents,
        written_agents=tuple(written),
        preserved_agents=tuple(agent for agent in preserved_agents if agent not in set(moved_agents)),
        summary={'checkpoint_move': evidence},
    )


__all__ = [
    'MoveAuthorityJournal',
    'preflight_moved_workers',
    'prepare_move_authority_journal',
    'restore_moved_runtime_record',
    'run_moved_agent_runtime_updates',
]
