"""Durable move-recovery fence for the reload move transaction.

The move transaction persists a minimal recovery intent here *before* the first
physical namespace mutation and upgrades it to a recovery-required fence when
compensation cannot prove a consistent namespace, or when the publication
outcome cannot be established. ``ensure`` consults :func:`move_recovery_fenced`
before any destructive recreation so an unresolved or crashed move can never
destroy the namespace. The marker is cleared only after verified compensation
or successful finalization; ordinary reload handoff expiry never clears it.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from storage.json_store import JsonStore
from storage.paths import PathLayout

from ccbd.models import SCHEMA_VERSION
from ccbd.reload_sensitive_diagnostics import redact_sensitive_diagnostics

_RECORD_TYPE = 'ccbd_move_recovery'

# Fault-injection agent name for reload-move stage drills: arm with
# ``ccb fault arm reload_move --task-id <stage>`` (count 1 fires once).
MOVE_RECOVERY_FAULT_AGENT = 'reload_move'


@dataclass(frozen=True)
class MoveRecoveryMarker:
    project_id: str
    started_at: str
    updated_at: str
    daemon_pid: int
    daemon_instance_id: str
    generation: int
    old_config_signature: str
    target_config_signature: str
    stage: str
    reason: str = ''
    recovery_required: bool = False
    namespace_epoch: int | None = None
    affected_agents: tuple[str, ...] = ()
    summaries: dict[str, object] = field(default_factory=dict)

    def to_record(self) -> dict[str, object]:
        return {
            'schema_version': SCHEMA_VERSION,
            'record_type': _RECORD_TYPE,
            'project_id': self.project_id,
            'started_at': self.started_at,
            'updated_at': self.updated_at,
            'daemon_pid': int(self.daemon_pid),
            'daemon_instance_id': self.daemon_instance_id,
            'generation': int(self.generation),
            'old_config_signature': self.old_config_signature,
            'target_config_signature': self.target_config_signature,
            'stage': self.stage,
            'reason': self.reason,
            'recovery_required': bool(self.recovery_required),
            'namespace_epoch': self.namespace_epoch,
            'affected_agents': list(self.affected_agents),
            'summaries': redact_sensitive_diagnostics(dict(self.summaries)),
        }

    @classmethod
    def from_record(cls, record: dict[str, object]) -> MoveRecoveryMarker:
        if record.get('schema_version') != SCHEMA_VERSION:
            raise ValueError(f'schema_version must be {SCHEMA_VERSION}')
        if record.get('record_type') != _RECORD_TYPE:
            raise ValueError(f"record_type must be '{_RECORD_TYPE}'")
        return cls(
            project_id=str(record.get('project_id') or ''),
            started_at=str(record.get('started_at') or ''),
            updated_at=str(record.get('updated_at') or ''),
            daemon_pid=int(record.get('daemon_pid') or 0),
            daemon_instance_id=str(record.get('daemon_instance_id') or ''),
            generation=int(record.get('generation') or 0),
            old_config_signature=str(record.get('old_config_signature') or ''),
            target_config_signature=str(record.get('target_config_signature') or ''),
            stage=str(record.get('stage') or ''),
            reason=str(record.get('reason') or ''),
            recovery_required=bool(record.get('recovery_required')),
            namespace_epoch=(
                int(record['namespace_epoch'])
                if record.get('namespace_epoch') is not None
                else None
            ),
            affected_agents=tuple(str(item) for item in tuple(record.get('affected_agents') or ())),
            summaries=dict(record.get('summaries') or {}),
        )

    def with_updates(self, **changes) -> MoveRecoveryMarker:
        return replace(self, **changes)


class MoveRecoveryStore:
    def __init__(self, layout: PathLayout, store: JsonStore | None = None) -> None:
        self._path = layout.ccbd_move_recovery_path
        self._store = store or JsonStore()

    def load(self) -> MoveRecoveryMarker | None:
        if not self._path.exists():
            return None
        return self._store.load(self._path, loader=MoveRecoveryMarker.from_record)

    def save(self, marker: MoveRecoveryMarker) -> None:
        self._store.save(
            self._path,
            marker,
            serializer=lambda value: value.to_record(),
        )

    def clear(self) -> None:
        try:
            self._path.unlink()
        except FileNotFoundError:
            return


def move_recovery_store(app) -> MoveRecoveryStore:
    return MoveRecoveryStore(app.paths)


def move_recovery_fenced(layout: PathLayout) -> dict[str, object] | None:
    """The fence payload when an unresolved move recovery marker exists.

    A present marker always fences: it is cleared on every clean exit, so any
    surviving marker — recovery-required, crash-interrupted, or unreadable —
    means the namespace may be inconsistent and recreation must stay refused
    until authenticated reconciliation clears it explicitly.
    """
    try:
        marker = MoveRecoveryStore(layout).load()
    except Exception as exc:
        return {
            'recovery_required': True,
            'reason': 'move_recovery_marker_unreadable',
            'error_type': type(exc).__name__,
            'error': str(exc),
        }
    if marker is None:
        return None
    return marker.to_record()


def move_recovery_holder(app) -> dict[str, object] | None:
    """The daemon holder identity binding the marker to this daemon, if known."""
    lease = getattr(app, 'lease', None)
    if lease is None:
        lease = app.mount_manager.load_state()
    daemon_pid = int(getattr(lease, 'ccbd_pid', 0) or 0)
    daemon_instance_id = str(getattr(lease, 'daemon_instance_id', '') or '').strip()
    generation = int(getattr(lease, 'generation', 0) or 0)
    if daemon_pid <= 0 or not daemon_instance_id or generation <= 0:
        return None
    return {
        'daemon_pid': daemon_pid,
        'daemon_instance_id': daemon_instance_id,
        'generation': generation,
    }


def begin_move_recovery_intent(
    app,
    *,
    old_config_signature: str,
    target_config_signature: str,
    stage: str,
    affected_agents: tuple[str, ...] = (),
    namespace_epoch: int | None = None,
) -> MoveRecoveryMarker:
    """Persist the crash fence before the first physical mutation.

    Fails closed: a missing daemon holder identity or an unsuccessful marker
    write raises, and the caller must refuse the move pre-mutation — a move
    without verified durable intent is never started.
    """
    holder = move_recovery_holder(app)
    if holder is None:
        raise RuntimeError('move recovery intent refused: daemon holder identity unavailable')
    marker = MoveRecoveryMarker(
        project_id=str(getattr(app, 'project_id', '') or ''),
        started_at=app.clock(),
        updated_at=app.clock(),
        daemon_pid=int(holder['daemon_pid']),
        daemon_instance_id=str(holder['daemon_instance_id']),
        generation=int(holder['generation']),
        old_config_signature=old_config_signature,
        target_config_signature=target_config_signature,
        stage=stage,
        affected_agents=tuple(affected_agents),
        namespace_epoch=namespace_epoch,
    )
    move_recovery_store(app).save(marker)
    return marker


def update_move_recovery_stage(
    app,
    marker: MoveRecoveryMarker | None,
    *,
    stage: str,
    reason: str = '',
    recovery_required: bool = False,
    summaries: dict[str, object] | None = None,
) -> MoveRecoveryMarker | None:
    if marker is None:
        return None
    marker = marker.with_updates(
        updated_at=app.clock(),
        stage=stage,
        reason=reason,
        recovery_required=recovery_required,
        summaries=dict(summaries or marker.summaries),
    )
    move_recovery_store(app).save(marker)
    return marker


def fence_move_recovery(
    app,
    marker: MoveRecoveryMarker | None,
    *,
    stage: str,
    reason: str,
    summaries: dict[str, object] | None = None,
    old_config_signature: str = '',
    target_config_signature: str = '',
) -> dict[str, object]:
    """Upgrade the marker to a durable recovery-required fence.

    A missing marker is recreated on demand — a fence that only lives in
    memory protects nothing. If even the on-demand creation cannot be persisted
    (holder identity unavailable, store failing), the result says so honestly:
    ``fenced: False`` — callers must surface the error instead of claiming a
    fence that does not exist.
    """
    if marker is None:
        try:
            marker = begin_move_recovery_intent(
                app,
                old_config_signature=old_config_signature,
                target_config_signature=target_config_signature,
                stage=stage,
            )
        except Exception as exc:
            return {
                'fenced': False,
                'recovery_required': True,
                'reason': reason,
                'fence_error': f'{type(exc).__name__}: {exc}',
            }
    marker = update_move_recovery_stage(
        app,
        marker,
        stage=stage,
        reason=reason,
        recovery_required=True,
        summaries=summaries,
    )
    record = marker.to_record()
    record['fenced'] = True
    return record


def fence_move_publication(
    app,
    *,
    old_config_signature: str,
    target_config_signature: str,
    stage: str,
    reason: str,
    summaries: dict[str, object] | None = None,
) -> dict[str, object]:
    """Persist a recovery fence for an ambiguous publication outcome.

    Used when no move transaction intent exists (non-move reloads): the marker
    is created on demand so an unresolved publish can never be forgotten.
    """
    marker = move_recovery_store(app).load()
    if marker is None:
        try:
            marker = begin_move_recovery_intent(
                app,
                old_config_signature=old_config_signature,
                target_config_signature=target_config_signature,
                stage=stage,
            )
        except Exception as exc:
            return {
                'fenced': False,
                'recovery_required': True,
                'reason': reason,
                'fence_error': f'{type(exc).__name__}: {exc}',
                **redact_sensitive_diagnostics(dict(summaries or {})),
            }
    try:
        return fence_move_recovery(
            app,
            marker,
            stage=stage,
            reason=reason,
            summaries=summaries,
        )
    except Exception as exc:
        return {
            'fenced': False,
            'recovery_required': True,
            'reason': reason,
            'fence_error': f'{type(exc).__name__}: {exc}',
            **redact_sensitive_diagnostics(dict(summaries or {})),
        }


def clear_move_recovery(app) -> None:
    move_recovery_store(app).clear()


def consume_move_fault(app, stage: str) -> dict[str, object] | None:
    """Consume a matching reload-move fault rule once for the named stage.

    Integrates with the existing fault-injection store: rules keyed to agent
    ``reload_move`` with ``task_id`` equal to the transaction stage fire a
    single injected failure at that boundary, then expire.
    """
    from fault_injection import FaultInjectionStore

    rules = list(FaultInjectionStore(app.paths).load_rules())
    for index, rule in enumerate(rules):
        if rule.agent_name != MOVE_RECOVERY_FAULT_AGENT or rule.task_id != stage:
            continue
        remaining = int(rule.remaining_count) - 1
        consumed = {
            'error_type': 'fault_injection',
            'fault_rule_id': rule.rule_id,
            'fault_stage': stage,
            'reason': rule.reason,
            'error': rule.error_message,
            'remaining_count': max(remaining, 0),
        }
        if remaining > 0:
            rules[index] = replace(rule, remaining_count=remaining, updated_at=app.clock())
        else:
            del rules[index]
        FaultInjectionStore(app.paths).save_rules(tuple(rules))
        return consumed
    return None


__all__ = [
    'MOVE_RECOVERY_FAULT_AGENT',
    'MoveRecoveryMarker',
    'MoveRecoveryStore',
    'begin_move_recovery_intent',
    'clear_move_recovery',
    'consume_move_fault',
    'fence_move_publication',
    'fence_move_recovery',
    'move_recovery_fenced',
    'move_recovery_holder',
    'move_recovery_store',
    'update_move_recovery_stage',
]
