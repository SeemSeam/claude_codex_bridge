from __future__ import annotations

from ccbd.reload_transaction_signature import (
    update_current_lease_config_signature,
    update_mounted_lifecycle_config_signature,
)


def rollback_signatures(
    app,
    old_signature: str | None,
    *,
    namespace_epoch: int | None,
    expected_generation: int,
    rollback_lease: bool,
    rollback_lifecycle: bool,
    namespace_handoff: dict[str, object] | None = None,
) -> dict[str, object]:
    # A provided handoff always participates: the caller only forwards one when
    # the namespace write was attempted, and the restore classifies the
    # persisted record (already restored / restorable / conflict) itself.
    result = _rollback_state(
        rollback_lease=rollback_lease,
        rollback_lifecycle=rollback_lifecycle,
        rollback_namespace=bool(namespace_handoff),
    )
    if not old_signature:
        return _missing_old_signature_result(result)
    if result['namespace_attempted']:
        _rollback_namespace_signature(app, namespace_handoff, result=result)
    if rollback_lifecycle:
        _rollback_lifecycle_signature(
            app,
            old_signature,
            namespace_epoch=namespace_epoch,
            expected_generation=expected_generation,
            result=result,
        )
    if rollback_lease:
        _rollback_lease_signature(
            app,
            old_signature,
            expected_generation=expected_generation,
            result=result,
        )
    return result


def _rollback_state(
    *,
    rollback_lease: bool,
    rollback_lifecycle: bool,
    rollback_namespace: bool,
) -> dict[str, object]:
    return {
        'attempted': bool(rollback_lease or rollback_lifecycle or rollback_namespace),
        'namespace_attempted': rollback_namespace,
        'complete': True,
        'lease': None,
        'lifecycle': None,
        'namespace': None,
        'errors': [],
    }


def _missing_old_signature_result(result: dict[str, object]) -> dict[str, object]:
    result['complete'] = not result['attempted']
    if result['attempted']:
        result['errors'] = ['old_config_signature_missing']
    return result


def _rollback_lease_signature(
    app,
    old_signature: str,
    *,
    expected_generation: int,
    result: dict[str, object],
) -> None:
    try:
        result['lease'] = update_current_lease_config_signature(
            app,
            old_signature,
            expected_generation=expected_generation,
        )
    except Exception as exc:
        _record_rollback_error(result, f'lease rollback failed: {exc}')


def _rollback_lifecycle_signature(
    app,
    old_signature: str,
    *,
    namespace_epoch: int | None,
    expected_generation: int,
    result: dict[str, object],
) -> None:
    try:
        result['lifecycle'] = update_mounted_lifecycle_config_signature(
            app,
            old_signature,
            namespace_epoch=namespace_epoch,
            expected_generation=expected_generation,
        )
    except Exception as exc:
        _record_rollback_error(result, f'lifecycle rollback failed: {exc}')


def _rollback_namespace_signature(
    app,
    namespace_handoff: dict[str, object] | None,
    *,
    result: dict[str, object],
) -> None:
    """Restore the exact namespace predecessor; conflicts stay fenced.

    Namespace rollback completeness participates in the overall signature
    rollback ``complete`` flag so an incomplete compensation is never
    classified as recovered (which would clear the durable recovery marker).
    """
    from ccbd.services.project_namespace_runtime.layout_signature import (
        restore_namespace_layout_signature,
    )

    handoff = namespace_handoff or {}
    controller = getattr(app, 'project_namespace', None)
    if controller is None:
        result['namespace'] = {
            'attempted': False,
            'complete': False,
            'state': 'unavailable',
            'predecessor': handoff.get('predecessor'),
            'errors': ['project namespace controller is unavailable'],
        }
        _record_rollback_error(result, 'namespace rollback failed: project namespace controller is unavailable')
        return
    restore = restore_namespace_layout_signature(
        controller,
        predecessor_record=handoff.get('predecessor'),
        successor_record=handoff.get('successor'),
    )
    result['namespace'] = restore
    if not restore.get('complete'):
        errors = '; '.join(str(item) for item in restore.get('errors') or ())
        _record_rollback_error(result, f"namespace rollback failed: {restore.get('state')}: {errors}")


def _record_rollback_error(result: dict[str, object], message: str) -> None:
    result['complete'] = False
    errors = list(result.get('errors') or [])
    errors.append(message)
    result['errors'] = errors


def fence_incomplete_signature_rollback(
    app,
    *,
    old_config_signature: str,
    target_config_signature: str,
    stage: str,
    rollback: dict[str, object],
) -> dict[str, object]:
    """Fence an ambiguous failed publication whose compensation is incomplete.

    Without a move transaction there is no journal abort to escalate the
    recovery marker, so an incomplete signature rollback (namespace state
    unverified or conflicting, or lease/lifecycle compensation refused) is
    fenced on demand via the existing publication fence; nothing is
    speculatively restored and the concurrent state is preserved.
    """
    from ccbd.reload_move_recovery import fence_move_publication

    return fence_move_publication(
        app,
        old_config_signature=old_config_signature or '',
        target_config_signature=target_config_signature or '',
        stage=stage,
        reason='signature_rollback_incomplete',
        summaries={
            'signature_rollback_complete': bool(rollback.get('complete')),
            'namespace': rollback.get('namespace'),
        },
    )


__all__ = ['fence_incomplete_signature_rollback', 'rollback_signatures']
