"""Guarded namespace layout-signature handoff for structural reloads.

The persisted ``layout_signature`` is the identity a warm start uses to decide
whether the live namespace still matches the desired topology
(``ensure_state.layout_recreate_reason``). A structural reload that physically
reworks the namespace must advance that persisted signature to the effective
target topology as part of publication; otherwise the next foreground start
reads a stale signature and recreates — killing the original namespace — for a
layout that already matches.

This module owns the only persistent mutation of that handoff: a full-record
compare-and-replace of ``layout_signature`` on the existing namespace state.
It performs no ensure, no reflow, no namespace recreation, no pane or server
mutation, no worker restart, no event writes, and no epoch advance.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace

from .additive_patch_namespace import ready_namespace_or_blocked
from ..project_namespace_state import ProjectNamespaceState
from .records import normalized_layout_signature

_IDENTITY_FIELDS = (
    'project_id',
    'namespace_epoch',
    'tmux_socket_path',
    'tmux_session_name',
    'namespace_backend_family',
    'backend_impl',
    'namespace_id',
    'namespace_session_name',
    'namespace_ipc_kind',
    'namespace_ipc_ref',
    'namespace_restore_token',
    'layout_version',
    'control_window_name',
    'control_window_id',
    'workspace_window_name',
    'workspace_window_id',
    'workspace_epoch',
    'ui_attachable',
)
_INT_FIELDS = frozenset({'namespace_epoch', 'layout_version', 'workspace_epoch'})
_BOOL_FIELDS = frozenset({'ui_attachable'})
# layout_signature is deliberately excluded here: its correspondence with the
# authenticated old graph topology (or idempotent match with the target) is the
# dedicated check below, not a projection identity comparison.


def advance_namespace_layout_signature(
    controller,
    *,
    namespace,
    old_signature: str | None,
    target_signature: str | None,
    guard=None,
) -> dict[str, object]:
    """Advance the persisted layout signature to the effective reload target.

    ``namespace`` is the pre-reload namespace projection loaded when the reload
    started; ``old_signature`` is the authenticated old graph topology
    signature; ``target_signature`` is the effective target topology signature.

    Refusals never write: a namespace whose identity changed under the reload,
    or whose persisted signature matches neither the old graph topology nor the
    target, is preserved untouched. An already-target signature is idempotent.

    ``guard`` is an optional zero-argument context manager (the reload
    ownership serialization plus daemon holder/generation checks); the
    compare-and-replace runs inside it so the persisted record is re-compared
    immediately before writing.
    """
    handoff = _handoff_record(old_signature=old_signature, target_signature=target_signature)
    target = normalized_layout_signature(target_signature)
    handoff['target_signature'] = target
    if not target:
        return _refused(handoff, 'namespace_signature_target_missing', 'reload target topology signature is empty')
    if namespace is None:
        return _refused(handoff, 'namespace_projection_missing', 'pre-reload namespace projection is unavailable')
    predecessor, blocked = ready_namespace_or_blocked(controller)
    if blocked is not None:
        reason, message = blocked
        return _refused(handoff, str(reason), str(message))
    handoff['predecessor'] = predecessor.to_record()
    handoff['previous_signature'] = normalized_layout_signature(predecessor.layout_signature)
    mismatch = _identity_mismatch(predecessor, namespace)
    if mismatch is not None:
        return _refused(
            handoff,
            'namespace_identity_changed',
            f'project namespace {mismatch} changed during reload publication',
        )
    if handoff['previous_signature'] == target:
        handoff['complete'] = True
        handoff['idempotent'] = True
        return handoff
    old = normalized_layout_signature(old_signature)
    if not old or handoff['previous_signature'] != old:
        return _refused(
            handoff,
            'namespace_signature_unrelated',
            'persisted layout signature does not match the authenticated old graph topology',
        )
    if guard is None:
        guard = nullcontext
    with guard():
        return _compare_and_replace(controller, handoff, predecessor=predecessor, target=target)


def restore_namespace_layout_signature(
    controller,
    *,
    predecessor_record: dict | None,
    successor_record: dict | None = None,
) -> dict[str, object]:
    """Restore the exact namespace predecessor after an unpublished reload.

    The exact predecessor means already restored; the exact owned successor
    permits restoration; any other record is a conflict that must be preserved
    and fenced, never blindly overwritten.
    """
    result: dict[str, object] = {
        'attempted': True,
        'complete': True,
        'state': 'not_armed',
        'predecessor': None,
        'errors': [],
    }
    if predecessor_record is None:
        result['attempted'] = False
        return result
    result['predecessor'] = dict(predecessor_record)
    try:
        persisted = controller._state_store.load()
    except Exception as exc:
        return _restore_incomplete(
            result,
            'unverified',
            f'namespace state unreadable during rollback: {type(exc).__name__}: {exc}',
        )
    if persisted is None:
        return _restore_incomplete(result, 'missing', 'project namespace state disappeared during rollback')
    if persisted.to_record() == predecessor_record:
        result['state'] = 'already_restored'
        return result
    if successor_record is None or persisted.to_record() != successor_record:
        return _restore_incomplete(
            result,
            'conflict',
            'persisted namespace state is neither the predecessor nor the owned successor',
        )
    predecessor = ProjectNamespaceState.from_record(predecessor_record)
    try:
        controller._state_store.save(predecessor)
        saved = controller._state_store.load()
    except Exception as exc:
        return _restore_incomplete(
            result,
            'unverified',
            f'namespace rollback write failed: {type(exc).__name__}: {exc}',
        )
    if saved is None or saved.to_record() != predecessor_record:
        return _restore_incomplete(result, 'unverified', 'namespace rollback did not restore the predecessor')
    result['state'] = 'restored'
    return result


def _compare_and_replace(
    controller,
    handoff: dict[str, object],
    *,
    predecessor,
    target: str,
) -> dict[str, object]:
    try:
        persisted = controller._state_store.load()
    except Exception as exc:
        return _refused(handoff, 'namespace_state_unreadable', f'{type(exc).__name__}: {exc}')
    if persisted is None:
        return _refused(handoff, 'namespace_missing', 'project namespace state disappeared during reload publication')
    if persisted.to_record() != handoff['predecessor']:
        return _refused(handoff, 'namespace_state_changed', 'project namespace state changed during reload publication')
    successor = replace(persisted, layout_signature=target)
    handoff['successor'] = successor.to_record()
    handoff['write_attempted_at'] = _controller_clock(controller)
    try:
        controller._state_store.save(successor)
    except Exception as exc:
        return _classify_write_outcome(controller, handoff, exc)
    return _verify_written(controller, handoff)


def _verify_written(controller, handoff: dict[str, object]) -> dict[str, object]:
    try:
        saved = controller._state_store.load()
    except Exception as exc:
        handoff['error_type'] = type(exc).__name__
        handoff['error'] = str(exc)
        return _refused(
            handoff,
            'namespace_signature_write_unverified',
            'layout signature replacement could not be verified against the persisted namespace state',
        )
    if saved is not None and saved.to_record() == handoff['successor']:
        handoff['written'] = True
        handoff['complete'] = True
        return handoff
    if saved is not None and saved.to_record() == handoff['predecessor']:
        return _refused(handoff, 'namespace_signature_write_failed', 'layout signature replacement did not persist')
    return _refused(
        handoff,
        'namespace_signature_write_unverified',
        'persisted namespace state matches neither the predecessor nor the owned successor',
    )


def _classify_write_outcome(
    controller,
    handoff: dict[str, object],
    exc: Exception,
) -> dict[str, object]:
    """A save exception does not prove the write failed: classify by state.

    The atomic replacement may have landed before the exception was raised; the
    persisted record is the only authority for what actually happened.
    """
    handoff['error_type'] = type(exc).__name__
    handoff['error'] = str(exc)
    try:
        saved = controller._state_store.load()
    except Exception as inner:
        return _refused(
            handoff,
            'namespace_signature_write_unverified',
            f'layout signature save failed and the persisted namespace state is unreadable: '
            f'{type(inner).__name__}: {inner}',
        )
    if saved is not None and saved.to_record() == handoff['successor']:
        handoff['written'] = True
        handoff['complete'] = True
        return handoff
    if saved is not None and saved.to_record() == handoff['predecessor']:
        return _refused(handoff, 'namespace_signature_write_failed', f'layout signature save failed: {exc}')
    return _refused(
        handoff,
        'namespace_signature_write_unverified',
        'persisted namespace state matches neither the predecessor nor the owned successor',
    )


def _handoff_record(*, old_signature: str | None, target_signature: str | None) -> dict[str, object]:
    return {
        'attempted': True,
        'written': False,
        'idempotent': False,
        'complete': False,
        'reason': None,
        'message': None,
        'error_type': None,
        'error': None,
        'old_signature': normalized_layout_signature(old_signature),
        'target_signature': normalized_layout_signature(target_signature),
        'previous_signature': None,
        'write_attempted_at': None,
        'predecessor': None,
        'successor': None,
    }


def _refused(handoff: dict[str, object], reason: str, message: str) -> dict[str, object]:
    handoff['reason'] = reason
    handoff['message'] = message
    handoff['complete'] = False
    return handoff


def _restore_incomplete(result: dict[str, object], state: str, message: str) -> dict[str, object]:
    result['state'] = state
    result['complete'] = False
    errors = list(result.get('errors') or [])
    errors.append(message)
    result['errors'] = errors
    return result


def _identity_mismatch(persisted, namespace) -> str | None:
    projected = getattr(namespace, '__dict__', None)
    if not isinstance(projected, dict):
        return 'namespace_projection'
    for field in _IDENTITY_FIELDS:
        if field not in projected:
            continue
        if not _values_match(field, getattr(persisted, field, None), projected.get(field)):
            return field
    return None


def _values_match(field: str, persisted_value, projected_value) -> bool:
    if field in _INT_FIELDS:
        try:
            return int(persisted_value) == int(projected_value)
        except (TypeError, ValueError):
            return False
    if field in _BOOL_FIELDS:
        return bool(persisted_value) == bool(projected_value)
    return _text(persisted_value) == _text(projected_value)


def _text(value) -> str:
    return str(value if value is not None else '').strip()


def _controller_clock(controller):
    clock = getattr(controller, '_clock', None)
    if not callable(clock):
        return None
    try:
        return clock()
    except Exception:
        return None


__all__ = ['advance_namespace_layout_signature', 'restore_namespace_layout_signature']
