"""Physical move journal for project namespace pane moves.

The journal is armed by the reload transaction owner before any namespace
mutation, binds to the backend built by the existing additive patch path, and
records every move milestone *before* the corresponding backend call. On
refusal it executes authenticated per-entry inverses in reverse physical
order; on confirmed publication it retires the move-emptied source windows.

Hard limits (mirrors the V2 safe-move plan):

- never blanket recreate: the inverse moves the *same authenticated pane*
  back onto a preserved source anchor and restores its original identity;
- never clean an artifact that is not proven to be created by this
  transaction;
- never inspect via destructive recovery (``ensure``) during rollback;
- source windows emptied exclusively by moves are kept alive (original
  sidebar, a retained agent, or a transaction-owned temporary anchor) until
  commit or rollback decides their fate.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace

from ccbd.reload_additive_agents import window_agent_names, window_map

from .backend import (
    apply_pane_identity,
    find_window,
    kill_pane,
    kill_window,
    list_windows,
    move_pane,
    session_alive,
    session_window_target,
    split_pane,
)
from .materialize_topology import existing_topology_agent_panes, topology_recreate_reason
from .patch_validation_targets import moved_agent_targets
from ..project_namespace_pane import (
    inspect_project_namespace_pane,
    snapshot_project_namespace_panes,
)


MOVE_MILESTONE_PREPARED = 'prepared'
MOVE_MILESTONE_MOVE_ATTEMPTED = 'move_attempted'
MOVE_MILESTONE_DESTINATION_OBSERVED = 'physical_destination_observed'
MOVE_MILESTONE_IDENTITY_APPLIED = 'identity_applied'
MOVE_MILESTONE_DESTINATION_VERIFIED = 'destination_verified'

_ATTEMPTED_MILESTONES = (
    MOVE_MILESTONE_MOVE_ATTEMPTED,
    MOVE_MILESTONE_DESTINATION_OBSERVED,
    MOVE_MILESTONE_IDENTITY_APPLIED,
    MOVE_MILESTONE_DESTINATION_VERIFIED,
)

_TEMPORARY_ANCHOR_ROLE = 'anchor'
_CREATED_WINDOW_KIND_DESTINATION = 'destination'
_CREATED_WINDOW_KIND_AUXILIARY = 'auxiliary'


@dataclass
class PaneMoveEntry:
    """One authenticated move with its captured pre-mutation evidence."""

    agent_name: str
    source_window: str
    source_window_id: str
    target_window: str
    destination_window_id: str
    source_pane_id: str
    anchor_pane_id: str
    anchor_kind: str
    anchor_direction: str
    identity: dict[str, object] = field(default_factory=dict)
    supervisor_pane_pid: int | None = None
    supervisor_command: str | None = None
    ccb_session_id: str | None = None
    milestone: str = MOVE_MILESTONE_PREPARED


@dataclass
class CreatedWindowRecord:
    """A window physically created by this transaction, with pane evidence."""

    window_name: str
    window_id: str
    kind: str = _CREATED_WINDOW_KIND_AUXILIARY
    panes: dict[str, dict[str, object]] = field(default_factory=dict)


@dataclass
class TemporaryAnchorRecord:
    pane_id: str
    window_name: str
    window_id: str
    direction: str


@dataclass
class DeferredRetirement:
    """A source window kept alive until commit retires it."""

    window_name: str
    window_id: str
    remaining_panes: tuple[str, ...]
    anchor_kinds: tuple[str, ...]


def move_pane_journal(
    controller,
    *,
    old_topology,
    new_topology,
    current=None,
    timeout_s: float | None = None,
):
    """Arm a move pane journal before any physical mutation.

    Validates the persisted namespace scope and raises before any mutation
    when the namespace is not safely addressable. The backend itself is built
    and attached by the patch path via :meth:`MovePaneJournal.bind`.
    """
    state = current
    if state is None:
        loader = getattr(controller, 'load', None)
        state = loader() if callable(loader) else None
    if state is None:
        raise RuntimeError('move pane journal requires a persisted project namespace')
    if str(getattr(state, 'project_id', '') or '').strip() != str(getattr(controller, '_project_id', '') or '').strip():
        raise RuntimeError('move pane journal refused: project_id mismatch with controller')
    if getattr(state, 'namespace_epoch', None) is None:
        raise RuntimeError('move pane journal refused: namespace epoch missing')
    if not str(getattr(state, 'tmux_session_name', '') or '').strip():
        raise RuntimeError('move pane journal refused: tmux session name missing')
    if not str(getattr(state, 'tmux_socket_path', '') or '').strip():
        raise RuntimeError('move pane journal refused: tmux socket path missing')
    if not bool(getattr(state, 'ui_attachable', True)):
        raise RuntimeError('move pane journal refused: project namespace is not UI attachable')
    return MovePaneJournal(
        controller,
        old_topology=old_topology,
        new_topology=new_topology,
        current=state,
        timeout_s=timeout_s,
    )


class MovePaneJournal:
    """Authenticated journal of physical pane moves for one patch."""

    def __init__(self, controller, *, old_topology, new_topology, current, timeout_s: float | None = None) -> None:
        self._controller = controller
        self._old_topology = old_topology
        self._new_topology = new_topology
        self._current = current
        self._timeout_s = timeout_s
        self._backend = None
        self._bound = False
        self._project_id = str(getattr(controller, '_project_id', '') or '')
        self._session_name = str(getattr(current, 'tmux_session_name', '') or '')
        self._epoch = int(getattr(current, 'namespace_epoch', 0) or 0)
        self._entries: dict[str, PaneMoveEntry] = {}
        self._entry_order: list[str] = []
        self._created_windows: dict[str, CreatedWindowRecord] = {}
        self._created_window_ids: dict[str, str] = {}
        self._temp_anchors: dict[str, TemporaryAnchorRecord] = {}
        self._deferred: list[DeferredRetirement] = []
        self._captured_windows: dict[str, str] = {}
        self._original_membership: dict[str, tuple[str, ...]] = {}
        self._original_agent_panes: dict[str, str] = {}
        self._moved_plan: set[tuple[str, str, str]] = set()
        self._finished = False
        self._last_summary: dict[str, object] | None = None

    # ------------------------------------------------------------------
    # introspection used by the patch path
    # ------------------------------------------------------------------

    @property
    def move_count(self) -> int:
        return len(self._entry_order)

    @property
    def source_windows(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(entry.source_window for entry in self._entries.values())
        )

    # ------------------------------------------------------------------
    # binding and pre-mutation authentication (plan section 2)
    # ------------------------------------------------------------------

    def bind(self, *, backend, controller, current, patch_plan, timeout_s: float | None = None) -> None:
        """Attach the patch backend and authenticate the move before mutation."""
        if self._bound:
            raise RuntimeError('move pane journal is already bound')
        self._controller = controller
        self._project_id = str(getattr(controller, '_project_id', '') or '') or self._project_id
        self._backend = backend
        self._current = current
        self._session_name = str(getattr(current, 'tmux_session_name', '') or '') or self._session_name
        self._epoch = int(getattr(current, 'namespace_epoch', 0) or 0) or self._epoch
        if timeout_s is not None:
            self._timeout_s = timeout_s
        self._bound = True

        moved = moved_agent_targets(self._old_topology, self._new_topology)
        if not moved:
            return

        plan_moves = set()
        for step in tuple((patch_plan or {}).get('steps') or ()):
            if not isinstance(step, dict):
                continue
            if str(step.get('action') or '') != 'move_agent_pane':
                continue
            plan_moves.add(
                (
                    str(step.get('window') or '').strip(),
                    str(step.get('target_window') or '').strip(),
                    str(step.get('agent') or '').strip(),
                )
            )
        if plan_moves != moved:
            raise RuntimeError(
                'move plan does not match the topology move set: '
                f'plan={sorted(plan_moves)} topology={sorted(moved)}'
            )
        self._moved_plan = moved

        if not session_alive(backend, self._session_name, timeout_s=self._timeout_s):
            raise RuntimeError('move pane journal refused: project namespace session is not alive')

        records = self._pane_records()
        context = self._inspection_context()
        self._original_agent_panes = dict(
            existing_topology_agent_panes(
                self._controller,
                context,
                topology_plan=self._old_topology,
                pane_records=records,
                namespace_epoch=self._epoch,
            )
        )
        missing = sorted({agent for _source, _target, agent in moved} - set(self._original_agent_panes))
        if missing:
            raise RuntimeError(f'moved agent panes not authoritatively resolvable: {missing}')

        old_windows = window_map(self._old_topology)
        new_window_names = {
            str(window.name) for window in tuple(getattr(self._new_topology, 'windows', ()) or ())
        }
        for window_name in sorted({source for source, _target, _agent in moved} | {target for _source, target, _agent in moved}):
            if window_name not in old_windows and window_name in new_window_names:
                # destination window is created by this patch; it is recorded
                # with its actual physical id when create_new_windows runs.
                continue
            record = find_window(
                backend,
                session_name=self._session_name,
                window_name=window_name,
                timeout_s=self._timeout_s,
            )
            if record is None or not str(record.window_id or '').strip():
                raise RuntimeError(f'move window missing or unidentifiable: {window_name!r}')
            window_id = str(record.window_id or '')
            self._captured_windows[window_name] = window_id
            self._original_membership[window_id] = tuple(
                sorted(self._window_membership(window_id, records=records))
            )

        moved_agents = sorted({agent for _source, _target, agent in moved})
        for agent_name in moved_agents:
            pane_id = self._original_agent_panes[agent_name]
            record = records.get(pane_id) if records is not None else None
            if record is None:
                record = self._inspect(pane_id)
            if record is None:
                raise RuntimeError(f'cannot authenticate pane for moved agent {agent_name!r}')
            source_window = self._agent_source_window(agent_name)
            if not self._move_authoritative(record, agent_name=agent_name, source_window=source_window):
                raise RuntimeError(
                    f'move authorization refused for {agent_name!r}: '
                    'physical window id/name and logical @ccb_window must match the old topology'
                )

    def _agent_source_window(self, agent_name: str) -> str:
        for source, _target, agent in self._moved_plan:
            if agent == agent_name:
                return source
        return ''

    # ------------------------------------------------------------------
    # milestones recorded by move_patch_agents
    # ------------------------------------------------------------------

    def prepare_move(
        self,
        agent_name: str,
        source_window: str,
        target_window: str,
        source_pane: str,
    ) -> PaneMoveEntry:
        """Capture pre-mutation evidence and secure the source anchor."""
        self._require_bound()
        if agent_name in self._entries:
            raise RuntimeError(f'move entry already journaled for agent {agent_name!r}')
        authoritative_pane = self._original_agent_panes.get(agent_name)
        if authoritative_pane is not None and authoritative_pane != source_pane:
            raise RuntimeError(f'authoritative pane changed for moved agent {agent_name!r}')

        source_record = self._window_by_name(source_window)
        source_window_id = str(getattr(source_record, 'window_id', '') or '') if source_record is not None else ''
        captured_source_id = self._captured_windows.get(source_window)
        if source_record is None or not source_window_id:
            raise RuntimeError(f'source window missing for moved agent {agent_name!r}: {source_window!r}')
        if captured_source_id is not None and captured_source_id != source_window_id:
            raise RuntimeError(f'source window identity changed for {source_window!r}')
        self._captured_windows[source_window] = source_window_id

        record = self._inspect(source_pane)
        if record is None:
            raise RuntimeError(f'cannot authenticate pane for moved agent {agent_name!r}')
        if not self._move_authoritative(record, agent_name=agent_name, source_window=source_window):
            raise RuntimeError(
                f'move authorization refused for {agent_name!r}: pane evidence does not match the old topology'
            )
        if str(record.window_id or '') != source_window_id:
            raise RuntimeError(f'pane {source_pane!r} is not physically in source window {source_window!r}')

        destination_window_id = self._destination_window_id(agent_name, target_window)
        anchor_pane, anchor_kind, anchor_direction = self._secure_source_anchor(
            agent_name,
            source_window=source_window,
            source_window_id=source_window_id,
            source_pane=source_pane,
        )
        entry = PaneMoveEntry(
            agent_name=agent_name,
            source_window=source_window,
            source_window_id=source_window_id,
            target_window=target_window,
            destination_window_id=destination_window_id,
            source_pane_id=source_pane,
            anchor_pane_id=anchor_pane,
            anchor_kind=anchor_kind,
            anchor_direction=anchor_direction,
            identity=self._capture_identity(record, agent_name=agent_name, source_window=source_window),
            supervisor_pane_pid=record.pane_pid,
            supervisor_command=record.pane_current_command,
            ccb_session_id=record.ccb_session_id,
        )
        self._entries[agent_name] = entry
        self._entry_order.append(agent_name)
        return entry

    def mark_move_attempted(self, agent_name: str) -> None:
        """Journal the move attempt *before* invoking the backend."""
        self._entry(agent_name).milestone = MOVE_MILESTONE_MOVE_ATTEMPTED

    def mark_destination_observed(self, agent_name: str) -> None:
        """Reinspect the physical pane right after the backend move call."""
        entry = self._entry(agent_name)
        record = self._inspect(entry.source_pane_id)
        if record is None:
            raise RuntimeError(f'moved pane vanished after move: {agent_name!r}')
        window_id = str(record.window_id or '')
        if window_id != entry.destination_window_id:
            if window_id == entry.source_window_id:
                raise RuntimeError(f'move did not take physical effect for agent {agent_name!r}')
            raise RuntimeError(f'moved pane {agent_name!r} is in an unexpected window: {window_id!r}')
        entry.milestone = MOVE_MILESTONE_DESTINATION_OBSERVED

    def mark_identity_applied(self, agent_name: str) -> None:
        self._entry(agent_name).milestone = MOVE_MILESTONE_IDENTITY_APPLIED

    def mark_destination_verified(self, agent_name: str) -> None:
        """Authenticate the moved pane at its destination."""
        entry = self._entry(agent_name)
        record = self._inspect(entry.source_pane_id)
        if record is None:
            raise RuntimeError(f'moved pane vanished at destination: {agent_name!r}')
        mismatch = self._destination_mismatch(entry, record)
        if mismatch is not None:
            raise RuntimeError(f'destination verification failed for {agent_name!r}: {mismatch}')
        entry.milestone = MOVE_MILESTONE_DESTINATION_VERIFIED

    # ------------------------------------------------------------------
    # milestones recorded by additive_patch_windows
    # ------------------------------------------------------------------

    def record_created_window(self, window_name: str, window_id: str | None) -> None:
        """Retain the actual physical window id of a destination window."""
        text = str(window_id or '').strip()
        if not text:
            return
        name = str(window_name)
        self._created_window_ids[name] = text
        moved_targets = {target for _source, target, _agent in self._moved_plan}
        kind = _CREATED_WINDOW_KIND_DESTINATION if name in moved_targets else _CREATED_WINDOW_KIND_AUXILIARY
        self._created_windows[name] = CreatedWindowRecord(window_name=name, window_id=text, kind=kind)

    def snapshot_created_windows(self) -> None:
        """Capture created-pane evidence for proven cleanup decisions."""
        for record in self._created_windows.values():
            evidence: dict[str, dict[str, object]] = {}
            for pane_id in self._window_membership(record.window_id):
                pane = self._inspect(pane_id)
                evidence[pane_id] = {
                    'pane_pid': pane.pane_pid if pane is not None else None,
                    'role': pane.role if pane is not None else None,
                    'slot_key': pane.slot_key if pane is not None else None,
                    'project_id': pane.project_id if pane is not None else None,
                    'managed_by': pane.managed_by if pane is not None else None,
                    'namespace_epoch': pane.namespace_epoch if pane is not None else None,
                }
            record.panes = evidence

    # ------------------------------------------------------------------
    # source retirement deferral (plan section 3A / 3E)
    # ------------------------------------------------------------------

    def maybe_defer_source(self, window_name: str, *, killable_agents: tuple[str, ...] | set[str]) -> bool:
        """Defer retirement of a source window emptied exclusively by moves.

        Returns False when the window also loses non-move agents: that removal
        keeps the existing immediate-removal contract. Raises when the window
        still holds panes this transaction cannot authenticate, because a
        blind ``kill-window`` could destroy an unexpected pane.
        """
        self._require_bound()
        if tuple(str(agent) for agent in tuple(killable_agents or ())):
            return False
        if window_name not in self._captured_windows:
            return False
        window_id = self._captured_windows[window_name]
        record = self._window_by_id(window_id)
        if record is None:
            return False
        membership = self._window_membership(window_id)
        kinds: list[str] = []
        for pane_id in membership:
            kind = self._retirement_anchor_kind(pane_id, window_id=window_id, window_name=window_name)
            if kind is None:
                raise RuntimeError(
                    f'unexpected pane {pane_id!r} in move-emptied source window {window_name!r}; '
                    'refusing to retire the window'
                )
            kinds.append(kind)
        self._deferred.append(
            DeferredRetirement(
                window_name=window_name,
                window_id=window_id,
                remaining_panes=tuple(membership),
                anchor_kinds=tuple(kinds),
            )
        )
        return True

    # ------------------------------------------------------------------
    # rollback (plan section 3C/3D)
    # ------------------------------------------------------------------

    def rollback(self) -> dict[str, object]:
        """Authenticated inverse of every attempted move, never raising."""
        if self._last_summary is not None:
            return dict(self._last_summary)
        summary: dict[str, object] = {
            'attempted': bool(self._entry_order),
            'complete': True,
            'actions': [],
            'conflicts': [],
            'errors': [],
            'restored_agents': [],
            'removed_artifacts': [],
        }
        self._last_summary = summary
        if not self._bound:
            return summary
        self._rollback_locked(summary)
        return summary

    def _rollback_locked(self, summary: dict[str, object]) -> None:
        actions = summary['actions']
        conflicts = summary['conflicts']
        errors = summary['errors']

        if not self._namespace_scope_alive():
            conflicts.append('namespace_session_unavailable')
            summary['complete'] = False
            return

        for agent_name in reversed(self._entry_order):
            entry = self._entries[agent_name]
            if entry.milestone not in _ATTEMPTED_MILESTONES:
                # never physically attempted: nothing to invert; the temporary
                # anchor (if any) is removed with the created artifacts below.
                continue
            try:
                self._invert_entry(entry, summary)
            except Exception as exc:  # noqa: BLE001 - never raise from rollback
                errors.append(f'{agent_name}:{type(exc).__name__}:{exc}')
                summary['complete'] = False

        try:
            self._cleanup_created_artifacts(summary)
        except Exception as exc:  # noqa: BLE001
            errors.append(f'cleanup:{type(exc).__name__}:{exc}')
            summary['complete'] = False

        if not self._entry_order:
            return
        try:
            self._verify_restoration(summary)
        except Exception as exc:  # noqa: BLE001
            errors.append(f'verify:{type(exc).__name__}:{exc}')
            summary['complete'] = False

        actions.append('rollback_examined')

    def _invert_entry(self, entry: PaneMoveEntry, summary: dict[str, object]) -> None:
        actions = summary['actions']
        conflicts = summary['conflicts']
        record = self._inspect(entry.source_pane_id)
        if record is None:
            conflicts.append(f'pane_missing:{entry.agent_name}:{entry.source_pane_id}')
            summary['complete'] = False
            return
        if not self._immutable_evidence_matches(entry, record):
            conflicts.append(f'pane_identity_changed:{entry.agent_name}')
            summary['complete'] = False
            return
        window_id = str(record.window_id or '')
        if window_id == entry.source_window_id:
            failure = self._restore_identity(entry)
            if failure is not None:
                conflicts.append(failure)
                summary['complete'] = False
                return
            actions.append(f'already_home:{entry.agent_name}')
            summary['restored_agents'].append(entry.agent_name)
            return
        if window_id != entry.destination_window_id:
            conflicts.append(f'unexpected_pane_location:{entry.agent_name}:{window_id or "unknown"}')
            summary['complete'] = False
            return
        if not self._restore_anchor_intact(entry):
            conflicts.append(f'restore_anchor_missing:{entry.agent_name}:{entry.source_window}')
            summary['complete'] = False
            return
        move_pane(
            self._backend,
            source_pane=entry.source_pane_id,
            anchor_pane=entry.anchor_pane_id,
            direction=entry.anchor_direction,
            timeout_s=self._timeout_s,
        )
        actions.append(f'move_back:{entry.agent_name}')
        moved_back = self._inspect(entry.source_pane_id)
        if moved_back is None or str(moved_back.window_id or '') != entry.source_window_id:
            conflicts.append(f'move_back_unverified:{entry.agent_name}')
            summary['complete'] = False
            return
        failure = self._restore_identity(entry)
        if failure is not None:
            conflicts.append(failure)
            summary['complete'] = False
            return
        self._reflow_restored_window(entry, summary)
        summary['restored_agents'].append(entry.agent_name)

    def _restore_anchor_intact(self, entry: PaneMoveEntry) -> bool:
        record = self._inspect(entry.anchor_pane_id)
        if record is None or not record.alive:
            return False
        if str(record.window_id or '') != entry.source_window_id:
            return False
        return self._scoped_ok(record)

    def _restore_identity(self, entry: PaneMoveEntry) -> str | None:
        """Re-apply the original authoritative identity and verify it."""
        identity = entry.identity
        apply_pane_identity(
            self._backend,
            pane_id=entry.source_pane_id,
            title=str(identity.get('title') or entry.agent_name),
            agent_label=str(identity.get('agent_label') or entry.agent_name),
            project_id=self._project_id,
            order_index=identity.get('order_index'),
            role='agent',
            slot_key=str(identity.get('slot_key') or entry.agent_name),
            window_name=entry.source_window,
            sidebar_instance=identity.get('sidebar_instance'),
            session_id=identity.get('session_id'),
            namespace_epoch=self._epoch,
            managed_by=str(identity.get('managed_by') or 'ccbd'),
        )
        record = self._inspect(entry.source_pane_id)
        if record is None:
            return f'identity_restore_unverified:{entry.agent_name}'
        mismatch = record.mismatch_reason(
            tmux_session_name=self._session_name,
            project_id=self._project_id,
            role='agent',
            slot_key=str(identity.get('slot_key') or entry.agent_name),
            managed_by='ccbd',
            namespace_epoch=self._epoch,
        )
        if mismatch is not None:
            return f'identity_restore_mismatch:{entry.agent_name}:{mismatch}'
        if str(record.ccb_window or '').strip() != entry.source_window:
            return f'identity_restore_mismatch:{entry.agent_name}:logical_window_mismatch'
        if str(record.window_id or '') != entry.source_window_id:
            return f'identity_restore_mismatch:{entry.agent_name}:tmux_window_id_mismatch'
        if (
            entry.supervisor_pane_pid is not None
            and record.pane_pid is not None
            and int(record.pane_pid) != int(entry.supervisor_pane_pid)
        ):
            return f'supervisor_changed:{entry.agent_name}'
        if (
            entry.ccb_session_id
            and record.ccb_session_id
            and str(record.ccb_session_id) != str(entry.ccb_session_id)
        ):
            return f'session_continuity_changed:{entry.agent_name}'
        return None

    def _reflow_restored_window(self, entry: PaneMoveEntry, summary: dict[str, object]) -> None:
        from .remove_patch_agents import reflow_window_after_agent_change

        affected = [entry.source_window]
        retained_destination = entry.target_window in {
            str(window.name) for window in tuple(getattr(self._old_topology, 'windows', ()) or ())
        }
        if retained_destination:
            affected.append(entry.target_window)
        for window_name in dict.fromkeys(affected):
            try:
                reflow_window_after_agent_change(
                    self._controller,
                    self._backend,
                    current=self._current,
                    topology_plan=self._old_topology,
                    window_name=window_name,
                    result=SimpleNamespace(
                        reflowed_windows=[],
                        reflow_errors={},
                    ),
                    timeout_s=self._timeout_s,
                )
            except Exception as exc:  # noqa: BLE001 - geometry failure is reported, not fatal
                summary['errors'].append(f'reflow:{window_name}:{type(exc).__name__}:{exc}')

    # ------------------------------------------------------------------
    # created artifact cleanup (plan section 3C: proven artifacts only)
    # ------------------------------------------------------------------

    def _cleanup_created_artifacts(self, summary: dict[str, object]) -> None:
        conflicts = summary['conflicts']
        removed_artifacts = summary['removed_artifacts']
        actions = summary['actions']
        moved_pane_ids = {entry.source_pane_id for entry in self._entries.values()}

        for pane_id, anchor in self._temp_anchors.items():
            record = self._inspect(pane_id)
            if record is None:
                continue
            if not self._temporary_anchor_authenticated(record, anchor):
                conflicts.append(f'temporary_anchor_unexpected:{pane_id}')
                summary['complete'] = False
                continue
            kill_pane(self._backend, pane_id=pane_id, timeout_s=self._timeout_s)
            if self._inspect(pane_id) is not None:
                conflicts.append(f'temporary_anchor_removal_unconfirmed:{pane_id}')
                summary['complete'] = False
                continue
            removed_artifacts.append(f'pane:{pane_id}')
            actions.append(f'removed_temporary_anchor:{anchor.window_name}')

        for record in self._created_windows.values():
            if record.kind != _CREATED_WINDOW_KIND_DESTINATION:
                continue
            if self._window_by_id(record.window_id) is None:
                actions.append(f'destination_already_absent:{record.window_name}')
                continue
            retained: list[str] = []
            for pane_id in self._window_membership(record.window_id):
                if pane_id in moved_pane_ids:
                    # An original pane of this transaction still sits in the
                    # created destination: its inverse did not complete. It is
                    # never disposable packaging, even when the captured
                    # creation evidence still matches its metadata.
                    retained.append(pane_id)
                elif not self._created_pane_proven(pane_id, record):
                    retained.append(pane_id)
            if retained:
                conflicts.append(
                    f'created_window_retained_unexpected_pane:{record.window_name}:{",".join(sorted(retained))}'
                )
                summary['complete'] = False
                continue
            kill_window(
                self._backend,
                target=session_window_target(self._session_name, record.window_id),
                timeout_s=self._timeout_s,
            )
            if self._window_by_id(record.window_id) is not None:
                conflicts.append(f'created_window_removal_unconfirmed:{record.window_name}')
                summary['complete'] = False
                continue
            removed_artifacts.append(f'window:{record.window_name}:{record.window_id}')
            actions.append(f'removed_created_window:{record.window_name}')

    def _created_pane_proven(self, pane_id: str, record: CreatedWindowRecord) -> bool:
        evidence = record.panes.get(pane_id)
        if evidence is None:
            return False
        # A pane carrying an agent identity inside a created destination is
        # additive-stage material or a mounted worker — never disposable
        # packaging — even when every captured field still matches.
        if str(evidence.get('role') or '') == 'agent':
            return False
        pane = self._inspect(pane_id)
        if pane is None:
            return True
        expected_epoch = evidence.get('namespace_epoch')
        if expected_epoch is not None and pane.namespace_epoch is not None:
            if int(pane.namespace_epoch) != int(expected_epoch):
                return False
        if (evidence.get('role') or None) != (pane.role or None):
            return False
        if (evidence.get('slot_key') or None) != (pane.slot_key or None):
            return False
        if (evidence.get('project_id') or None) != (pane.project_id or None):
            return False
        captured_pid = evidence.get('pane_pid')
        if captured_pid is not None and pane.pane_pid is not None and int(pane.pane_pid) != int(captured_pid):
            return False
        return True

    # ------------------------------------------------------------------
    # independent restoration verification (plan section 3D)
    # ------------------------------------------------------------------

    def _verify_restoration(self, summary: dict[str, object]) -> None:
        conflicts = summary['conflicts']
        records = self._pane_records()
        if not records:
            conflicts.append('restoration_evidence_unavailable')
            summary['complete'] = False
            return
        context = self._inspection_context()
        current_mapping = existing_topology_agent_panes(
            self._controller,
            context,
            topology_plan=self._old_topology,
            pane_records=records,
            namespace_epoch=self._epoch,
        )
        for entry in self._entries.values():
            if current_mapping.get(entry.agent_name) != self._original_agent_panes.get(entry.agent_name):
                conflicts.append(f'restoration_mismatch:{entry.agent_name}')
                summary['complete'] = False
                continue
            record = records.get(entry.source_pane_id)
            if record is None:
                conflicts.append(f'restored_pane_missing:{entry.agent_name}')
                summary['complete'] = False
                continue
            if (
                entry.supervisor_pane_pid is not None
                and record.pane_pid is not None
                and int(record.pane_pid) != int(entry.supervisor_pane_pid)
            ):
                conflicts.append(f'supervisor_changed:{entry.agent_name}')
                summary['complete'] = False

        moved_sources = dict.fromkeys(entry.source_window for entry in self._entries.values())
        for window_name in moved_sources:
            window_id = self._captured_windows.get(window_name)
            if not window_id:
                continue
            if self._window_by_id(window_id) is None:
                conflicts.append(f'source_window_missing:{window_name}')
                summary['complete'] = False
                continue
            membership = tuple(sorted(self._window_membership(window_id, records=records)))
            if membership != self._original_membership.get(window_id, ()):
                conflicts.append(f'source_membership_changed:{window_name}')
                summary['complete'] = False

        reason = topology_recreate_reason(
            self._controller,
            context,
            topology_plan=self._old_topology,
            pane_records=records,
            namespace_epoch=self._epoch,
        )
        if reason is not None:
            summary['topology_recreate_reason'] = reason
            if reason.startswith(('topology_sidebar_panes_changed', 'topology_cmd_panes_changed')):
                conflicts.append(f'topology_recreate_reason:{reason}')
                summary['complete'] = False

    # ------------------------------------------------------------------
    # commit: retire emptied sources (plan section 3E)
    # ------------------------------------------------------------------

    def commit(self) -> dict[str, object]:
        """Retire deferred source windows after confirmed publication."""
        if self._last_summary is not None:
            return dict(self._last_summary)
        summary: dict[str, object] = {
            'attempted': bool(self._deferred),
            'complete': True,
            'actions': [],
            'conflicts': [],
            'errors': [],
            'removed_artifacts': [],
        }
        self._last_summary = summary
        if not self._bound:
            return summary
        self._commit_locked(summary)
        return summary

    def _commit_locked(self, summary: dict[str, object]) -> None:
        conflicts = summary['conflicts']
        errors = summary['errors']
        removed_artifacts = summary['removed_artifacts']
        actions = summary['actions']

        if not self._namespace_scope_alive():
            conflicts.append('namespace_session_unavailable')
            summary['complete'] = False
            return
        if not self._namespace_state_unchanged():
            conflicts.append('namespace_state_changed_since_capture')
            summary['complete'] = False
            return

        retired_windows: set[str] = set()
        for retirement in self._deferred:
            try:
                self._retire_source(retirement, summary)
                retired_windows.add(retirement.window_name)
            except Exception as exc:  # noqa: BLE001 - degraded cleanup, never raise
                errors.append(f'retire:{retirement.window_name}:{type(exc).__name__}:{exc}')
                summary['complete'] = False

        for pane_id, anchor in self._temp_anchors.items():
            if anchor.window_name in retired_windows:
                continue
            record = self._inspect(pane_id)
            if record is None:
                continue
            if not self._temporary_anchor_authenticated(record, anchor):
                conflicts.append(f'temporary_anchor_unexpected:{pane_id}')
                summary['complete'] = False
                continue
            try:
                kill_pane(self._backend, pane_id=pane_id, timeout_s=self._timeout_s)
                removed_artifacts.append(f'pane:{pane_id}')
                actions.append(f'removed_temporary_anchor:{anchor.window_name}')
            except Exception as exc:  # noqa: BLE001
                errors.append(f'temporary_anchor:{pane_id}:{type(exc).__name__}:{exc}')
                summary['complete'] = False

        summary['complete'] = bool(summary['complete']) and not conflicts and not errors

    def _retire_source(self, retirement: DeferredRetirement, summary: dict[str, object]) -> None:
        conflicts = summary['conflicts']
        removed_artifacts = summary['removed_artifacts']
        actions = summary['actions']
        window_name = retirement.window_name
        protected = {
            str(getattr(self._current, 'workspace_window_name', '') or '').strip(),
            str(getattr(self._current, 'control_window_name', '') or '').strip(),
            str(getattr(self._old_topology, 'entry_window', '') or '').strip(),
        }
        if window_name in {name for name in protected if name}:
            conflicts.append(f'refused_protected_window_retirement:{window_name}')
            summary['complete'] = False
            return
        committed_names = {
            str(window.name) for window in tuple(getattr(self._new_topology, 'windows', ()) or ())
        }
        if window_name in committed_names:
            conflicts.append(f'source_present_in_committed_topology:{window_name}')
            summary['complete'] = False
            return

        record = self._window_by_id(retirement.window_id)
        if record is None:
            actions.append(f'source_already_absent:{window_name}')
            return

        membership = self._window_membership(retirement.window_id)
        if set(membership) != set(retirement.remaining_panes):
            conflicts.append(f'unexpected_remaining_panes:{window_name}')
            summary['complete'] = False
            return
        for pane_id in retirement.remaining_panes:
            pane = self._inspect(pane_id)
            if pane is None or str(pane.window_id or '') != retirement.window_id:
                conflicts.append(f'remaining_pane_unauthenticated:{window_name}:{pane_id}')
                summary['complete'] = False
                return
            kind = self._retirement_anchor_kind(pane_id, window_id=retirement.window_id, window_name=window_name)
            if kind is None:
                conflicts.append(f'remaining_pane_unauthenticated:{window_name}:{pane_id}')
                summary['complete'] = False
                return

        for pane_id in retirement.remaining_panes:
            kill_pane(self._backend, pane_id=pane_id, timeout_s=self._timeout_s)
            actions.append(f'killed_remaining_pane:{window_name}:{pane_id}')
            removed_artifacts.append(f'pane:{pane_id}')
        # tmux retires a window once its last pane leaves; mux backends may
        # keep an empty window record. Retirement is confirmed when the
        # window is gone or provably holds no panes.
        remaining_record = self._window_by_id(retirement.window_id)
        if remaining_record is not None and self._window_membership(retirement.window_id):
            conflicts.append(f'retirement_unconfirmed:{window_name}')
            summary['complete'] = False
            return
        removed_artifacts.append(f'window:{window_name}:{retirement.window_id}')
        actions.append(f'retired_source:{window_name}')

    # ------------------------------------------------------------------
    # evidence helpers
    # ------------------------------------------------------------------

    def to_record(self) -> dict[str, object]:
        """Compact diagnostic evidence for reload results (ids only)."""
        return {
            'entries': {
                agent_name: {
                    'source_window': entry.source_window,
                    'target_window': entry.target_window,
                    'pane_id': entry.source_pane_id,
                    'anchor_kind': entry.anchor_kind,
                    'milestone': entry.milestone,
                }
                for agent_name, entry in self._entries.items()
            },
            'created_destination_windows': [
                record.window_name for record in self._created_windows.values()
                if record.kind == _CREATED_WINDOW_KIND_DESTINATION
            ],
            'deferred_retirements': [
                retirement.window_name for retirement in self._deferred
            ],
            'temporary_anchors': sorted(self._temp_anchors),
            'finalized': self._finished,
        }

    def _require_bound(self) -> None:
        if not self._bound:
            raise RuntimeError('move pane journal is not bound to a backend')

    def _inspection_context(self) -> SimpleNamespace:
        workspace_window_name = str(getattr(self._current, 'workspace_window_name', '') or '').strip()
        return SimpleNamespace(
            backend=self._backend,
            current=self._current,
            desired_session_name=self._session_name,
            desired_workspace_window_name=workspace_window_name
            or str(getattr(self._old_topology, 'entry_window', '') or '').strip(),
        )

    def _namespace_scope_alive(self) -> bool:
        try:
            return bool(session_alive(self._backend, self._session_name, timeout_s=self._timeout_s))
        except Exception:  # noqa: BLE001
            return False

    def _namespace_state_unchanged(self) -> bool:
        try:
            loader = getattr(self._controller, 'load', None)
            state = loader() if callable(loader) else self._current
        except Exception:  # noqa: BLE001
            return False
        if state is None:
            return False
        return (
            str(getattr(state, 'tmux_session_name', '') or '') == self._session_name
            and int(getattr(state, 'namespace_epoch', 0) or 0) == self._epoch
            and str(getattr(state, 'tmux_socket_path', '') or '') == str(getattr(self._current, 'tmux_socket_path', '') or '')
        )

    def _pane_records(self) -> dict | None:
        try:
            records = snapshot_project_namespace_panes(self._backend)
        except Exception:  # noqa: BLE001
            records = None
        if records:
            return dict(records)
        resolved: dict[str, object] = {}
        for pane_id in self._list_panes_by_identity():
            record = self._inspect(pane_id)
            if record is not None:
                resolved[pane_id] = record
        return resolved or None

    def _list_panes_by_identity(self) -> list[str]:
        matcher = getattr(self._backend, 'list_panes_by_user_options', None)
        if not callable(matcher):
            return []
        expected = {
            '@ccb_project_id': self._project_id,
            '@ccb_managed_by': 'ccbd',
            '@ccb_namespace_epoch': str(self._epoch),
        }
        try:
            candidates = matcher(expected)
        except Exception:  # noqa: BLE001
            return []
        return [str(pane_id) for pane_id in tuple(candidates or ()) if str(pane_id or '').strip()]

    def _inspect(self, pane_id: str):
        text = str(pane_id or '').strip()
        if not text:
            return None
        record = None
        try:
            record = inspect_project_namespace_pane(self._backend, text, launch_evidence=True)
        except Exception:  # noqa: BLE001
            record = None
        if record is None:
            try:
                record = inspect_project_namespace_pane(self._backend, text)
            except Exception:  # noqa: BLE001
                return None
        return record

    def _window_membership(self, window_id: str, *, records: dict | None = None) -> list[str]:
        text = str(window_id or '').strip()
        resolved = self._pane_records() if records is None else records
        if resolved:
            return [pane_id for pane_id, record in resolved.items() if str(record.window_id or '') == text]
        return []

    def _window_by_name(self, window_name: str):
        try:
            return find_window(
                self._backend,
                session_name=self._session_name,
                window_name=window_name,
                timeout_s=self._timeout_s,
            )
        except Exception:  # noqa: BLE001
            return None

    def _window_by_id(self, window_id: str):
        text = str(window_id or '').strip()
        if not text:
            return None
        try:
            windows = list_windows(self._backend, self._session_name, timeout_s=self._timeout_s)
        except Exception:  # noqa: BLE001
            return None
        for record in windows:
            if str(record.window_id or '') == text:
                return record
        return None

    def _scoped_ok(self, record) -> bool:
        """Namespace scope (session/project/owner/epoch) authentication."""
        return record.matches_authoritative_topology(
            tmux_session_name=self._session_name,
            project_id=self._project_id,
            managed_by='ccbd',
            namespace_epoch=self._epoch,
        )

    def _move_authoritative(self, record, *, agent_name: str, source_window: str) -> bool:
        if record is None:
            return False
        if not record.alive:
            return False
        # Move authorization is stricter than the general matcher: require an
        # explicit physical window id, the physical window name and the
        # logical @ccb_window to agree with the old topology.
        if not str(record.window_id or '').strip():
            return False
        if str(record.window_name or '').strip() != source_window:
            return False
        if str(record.ccb_window or '').strip() != source_window:
            return False
        if record.role != 'agent' or str(record.slot_key or '') != agent_name:
            return False
        return self._scoped_ok(record)

    def _immutable_evidence_matches(self, entry: PaneMoveEntry, record) -> bool:
        if record is None or not record.alive:
            return False
        if not self._scoped_ok(record):
            return False
        if record.role != 'agent' or str(record.slot_key or '') != entry.agent_name:
            return False
        if (
            entry.supervisor_pane_pid is not None
            and record.pane_pid is not None
            and int(record.pane_pid) != int(entry.supervisor_pane_pid)
        ):
            return False
        if (
            entry.ccb_session_id
            and record.ccb_session_id
            and str(record.ccb_session_id) != str(entry.ccb_session_id)
        ):
            return False
        return True

    def _destination_mismatch(self, entry: PaneMoveEntry, record) -> str | None:
        if str(record.window_id or '') != entry.destination_window_id:
            return f'tmux_window_id_mismatch:{record.window_id!r}'
        if str(record.ccb_window or '').strip() != entry.target_window:
            return 'logical_window_mismatch'
        if record.role != 'agent' or str(record.slot_key or '') != entry.agent_name:
            return 'pane_identity_mismatch'
        if not self._scoped_ok(record):
            return 'namespace_scope_mismatch'
        if (
            entry.supervisor_pane_pid is not None
            and record.pane_pid is not None
            and int(record.pane_pid) != int(entry.supervisor_pane_pid)
        ):
            return 'supervisor_changed'
        return None

    def _capture_identity(self, record, *, agent_name: str, source_window: str) -> dict[str, object]:
        order_index = self._old_topology_order_index(agent_name, source_window)
        return {
            'title': record.pane_title or agent_name,
            'agent_label': record.agent_label or agent_name,
            'slot_key': record.slot_key or agent_name,
            'order_index': order_index,
            'sidebar_instance': record.sidebar_instance,
            'session_id': record.ccb_session_id,
            'managed_by': record.managed_by or 'ccbd',
        }

    def _old_topology_order_index(self, agent_name: str, window_name: str) -> int | None:
        window = window_map(self._old_topology).get(window_name)
        if window is None:
            return None
        try:
            return window_agent_names(window).index(agent_name)
        except ValueError:
            return None

    def _destination_window_id(self, agent_name: str, target_window: str) -> str:
        created = self._created_window_ids.get(target_window)
        if created:
            return created
        record = self._window_by_name(target_window)
        if record is None or not str(record.window_id or '').strip():
            raise RuntimeError(f'destination window missing for moved agent {agent_name!r}: {target_window!r}')
        window_id = str(record.window_id or '')
        captured = self._captured_windows.get(target_window)
        if captured is not None and captured != window_id:
            raise RuntimeError(f'destination window identity changed for {target_window!r}')
        self._captured_windows.setdefault(target_window, window_id)
        return window_id

    def _secure_source_anchor(
        self,
        agent_name: str,
        *,
        source_window: str,
        source_window_id: str,
        source_pane: str,
    ) -> tuple[str, str, str]:
        records = self._pane_records()
        anchor = self._select_static_anchor(source_window, source_window_id=source_window_id, records=records)
        if anchor is not None:
            return anchor
        membership = self._window_membership(source_window_id, records=records)
        remaining = [pane_id for pane_id in membership if pane_id != source_pane]
        if not remaining:
            return self._create_temporary_anchor(
                source_window=source_window,
                source_window_id=source_window_id,
                source_pane=source_pane,
            )
        # The window survives this move: anchor the inverse onto an
        # authenticated pane that stays behind. Rollback revalidates it.
        transient = self._select_transient_anchor(source_window, source_window_id=source_window_id, remaining=remaining)
        if transient is None:
            raise RuntimeError(
                f'no authenticated restore anchor in source window {source_window!r} for {agent_name!r}'
            )
        return transient, 'transient', self._anchor_direction(source_window)

    def _select_transient_anchor(
        self,
        source_window: str,
        *,
        source_window_id: str,
        remaining: list[str],
    ) -> str | None:
        old_window = window_map(self._old_topology).get(source_window)
        old_agents = set(window_agent_names(old_window)) if old_window is not None else set()
        for pane_id in remaining:
            record = self._inspect(pane_id)
            if record is None or not record.alive or str(record.window_id or '') != source_window_id:
                continue
            if not self._scoped_ok(record):
                continue
            if record.role == 'agent' and str(record.slot_key or '') in old_agents:
                return pane_id
        return None

    def _select_static_anchor(
        self,
        source_window: str,
        *,
        source_window_id: str,
        records: dict | None,
    ) -> tuple[str, str, str] | None:
        direction = self._anchor_direction(source_window)
        old_window = window_map(self._old_topology).get(source_window)
        old_agents = window_agent_names(old_window) if old_window is not None else ()
        new_agent_windows = {
            str(agent_name): str(window.name)
            for window in tuple(getattr(self._new_topology, 'windows', ()) or ())
            for agent_name in window_agent_names(window)
        }
        moving = {agent for agent, _source, _target in self._moved_plan} | set(self._entry_order)
        for agent_name in old_agents:
            if agent_name in moving:
                continue
            if new_agent_windows.get(agent_name) != source_window:
                continue
            pane_id = self._original_agent_panes.get(agent_name)
            if not pane_id:
                continue
            record = records.get(pane_id) if records else None
            if record is None:
                record = self._inspect(pane_id)
            if record is None or str(record.window_id or '') != source_window_id:
                continue
            if not record.matches_authoritative_topology(
                tmux_session_name=self._session_name,
                project_id=self._project_id,
                role='agent',
                slot_key=agent_name,
                managed_by='ccbd',
                namespace_epoch=self._epoch,
            ):
                continue
            return pane_id, 'agent', direction
        if records:
            for pane_id, record in records.items():
                if str(record.window_id or '') != source_window_id:
                    continue
                if record.matches_authoritative_topology(
                    tmux_session_name=self._session_name,
                    project_id=self._project_id,
                    role='sidebar',
                    slot_key=f'sidebar:{source_window}',
                    sidebar_instance=source_window,
                    managed_by='ccbd',
                    namespace_epoch=self._epoch,
                ):
                    return pane_id, 'sidebar', direction
        return None

    def _anchor_direction(self, window_name: str) -> str:
        window = window_map(self._old_topology).get(window_name)
        sidebar = getattr(window, 'sidebar', None) if window is not None else None
        position = str(getattr(sidebar, 'position', 'left') or 'left')
        return 'left' if position == 'right' else 'right'

    def _create_temporary_anchor(
        self,
        *,
        source_window: str,
        source_window_id: str,
        source_pane: str,
    ) -> tuple[str, str, str]:
        direction = self._anchor_direction(source_window)
        pane_id = split_pane(
            self._backend,
            target=source_pane,
            direction=direction,
            percent=50,
            project_root=str(getattr(self._controller, '_layout').project_root),
            timeout_s=self._timeout_s,
        )
        apply_pane_identity(
            self._backend,
            pane_id=pane_id,
            title='move-anchor',
            agent_label='move-anchor',
            project_id=self._project_id,
            role=_TEMPORARY_ANCHOR_ROLE,
            slot_key=f'anchor:{source_window}',
            window_name=source_window,
            namespace_epoch=self._epoch,
            managed_by='ccbd',
        )
        record = self._inspect(pane_id)
        if (
            record is None
            or str(record.window_id or '') != source_window_id
            or record.role != _TEMPORARY_ANCHOR_ROLE
            or not self._scoped_ok(record)
        ):
            raise RuntimeError(
                f'temporary move anchor failed authentication in source window {source_window!r}'
            )
        self._temp_anchors[pane_id] = TemporaryAnchorRecord(
            pane_id=pane_id,
            window_name=source_window,
            window_id=source_window_id,
            direction=direction,
        )
        return pane_id, 'temporary', direction

    def _temporary_anchor_authenticated(self, record, anchor: TemporaryAnchorRecord) -> bool:
        if record.role != _TEMPORARY_ANCHOR_ROLE or str(record.slot_key or '') != f'anchor:{anchor.window_name}':
            return False
        if str(record.window_id or '') != anchor.window_id:
            return False
        return self._scoped_ok(record)

    def _retirement_anchor_kind(self, pane_id: str, *, window_id: str, window_name: str) -> str | None:
        if pane_id in self._temp_anchors:
            anchor = self._temp_anchors[pane_id]
            record = self._inspect(pane_id)
            if record is not None and self._temporary_anchor_authenticated(record, anchor):
                return 'temporary'
            return None
        record = self._inspect(pane_id)
        if record is None or str(record.window_id or '') != window_id:
            return None
        if record.matches_authoritative_topology(
            tmux_session_name=self._session_name,
            project_id=self._project_id,
            role='sidebar',
            slot_key=f'sidebar:{window_name}',
            sidebar_instance=window_name,
            managed_by='ccbd',
            namespace_epoch=self._epoch,
        ):
            return 'sidebar'
        return None

    def _entry(self, agent_name: str) -> PaneMoveEntry:
        entry = self._entries.get(agent_name)
        if entry is None:
            raise RuntimeError(f'no journaled move entry for agent {agent_name!r}')
        return entry


__all__ = ['MovePaneJournal', 'move_pane_journal']
