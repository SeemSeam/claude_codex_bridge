from __future__ import annotations

from ccbd.reload_apply_models import AdditiveReloadApplyResult
from ccbd.reload_apply_publish import publish_transaction
from ccbd.reload_apply_results import (
    graph_signature,
    message_of,
    namespace_residue,
    not_published_diagnostics,
    reason_of,
    runtime_residue,
    stage_result,
    status_of,
)
from ccbd.reload_move_transaction import move_recovery_untouched
from ccbd.reload_sensitive_diagnostics import redact_sensitive_diagnostics
from ccbd.reload_transaction_records import record


def namespace_patch_failed(old_graph, target_graph, plan, namespace_patch, move_recovery=None):
    patch_record = record(namespace_patch) or {}
    patch_diagnostics = redact_sensitive_diagnostics(dict(patch_record.get('diagnostics') or {}))
    message = message_of(namespace_patch)
    if not message:
        error = str(patch_diagnostics.get('error') or '').strip()
        if error:
            message = f'{patch_diagnostics.get("error_type", "error")}: {error}'
    diagnostics = {
        'reason': reason_of(namespace_patch, fallback='namespace_patch_failed'),
        'message': message,
        **{
            key: value
            for key, value in patch_diagnostics.items()
            if str(key).startswith('error_')
        },
        'namespace_residue': namespace_residue(namespace_patch),
        **not_published_diagnostics(),
    }
    if move_recovery is not None:
        diagnostics['move_recovery'] = move_recovery
    return stage_result(
        'blocked' if status_of(namespace_patch) == 'blocked' else 'failed',
        'namespace_patch',
        old_graph,
        target_graph,
        plan,
        namespace_patch=namespace_patch,
        diagnostics=diagnostics,
    )


def runtime_mount_failed(
    old_graph,
    target_graph,
    plan,
    namespace_patch,
    runtime_mount,
    move_recovery=None,
):
    diagnostics = {
        'reason': reason_of(runtime_mount, fallback='runtime_mount_failed'),
        'message': message_of(runtime_mount),
        'namespace_residue': namespace_residue(namespace_patch),
        'runtime_residue': runtime_residue(runtime_mount),
        **not_published_diagnostics(),
    }
    if move_recovery is not None:
        diagnostics['move_recovery'] = move_recovery
    return stage_result(
        'blocked' if status_of(runtime_mount) == 'blocked' else 'failed',
        'runtime_mount',
        old_graph,
        target_graph,
        plan,
        namespace_patch=namespace_patch,
        runtime_mount=runtime_mount,
        diagnostics=diagnostics,
    )


def move_recovery_blocked_result(old_graph, plan, fenced):
    """Refuse any structural reload while an unresolved move recovery fence exists."""
    return AdditiveReloadApplyResult(
        status='blocked',
        stage='move_recovery',
        plan_class=str((plan or {}).get('plan_class') or ''),
        old_graph_version=getattr(old_graph, 'version', None),
        target_graph_version=None,
        old_config_signature=graph_signature(old_graph),
        new_config_signature=graph_signature(old_graph),
        diagnostics={
            'reason': 'move_recovery_required',
            'message': (
                'an unresolved reload move holds the recovery fence; '
                'authenticated reconciliation is required before another reload'
            ),
            'move_recovery_fenced': fenced,
            'move_recovery': move_recovery_untouched(),
            **not_published_diagnostics(),
        },
    )


def publish_stage(
    app,
    old_graph,
    target_graph,
    plan,
    *,
    namespace,
    namespace_patch,
    runtime_mount,
    publish_transaction_fn,
    publish_graph_fn,
    update_lease_config_signature_fn,
    update_lifecycle_config_signature_fn,
    move_transaction=None,
):
    transaction = publish_transaction(
        app,
        target_graph,
        namespace=namespace,
        namespace_patch=namespace_patch,
        runtime_mount=runtime_mount,
        publish_transaction_fn=publish_transaction_fn,
        publish_graph_fn=publish_graph_fn,
        update_lease_config_signature_fn=update_lease_config_signature_fn,
        update_lifecycle_config_signature_fn=update_lifecycle_config_signature_fn,
        move_transaction=move_transaction,
    )
    if status_of(transaction) != 'published':
        return publish_failed(
            old_graph,
            target_graph,
            plan,
            namespace_patch,
            runtime_mount,
            transaction,
            move_transaction=move_transaction,
        )
    transaction_record = record(transaction)
    diagnostics = dict((transaction_record or {}).get('diagnostics') or {})
    move_recovery = _finalize_move_transaction(move_transaction)
    if move_recovery is not None:
        diagnostics.setdefault('move_recovery', move_recovery)
    return stage_result(
        'published',
        'publish_transaction',
        old_graph,
        target_graph,
        plan,
        namespace_patch=namespace_patch,
        runtime_mount=runtime_mount,
        publish_transaction=transaction,
        diagnostics=diagnostics,
    )


def publish_failed(
    old_graph,
    target_graph,
    plan,
    namespace_patch,
    runtime_mount,
    transaction,
    move_transaction=None,
):
    transaction_record = record(transaction)
    diagnostics = dict((transaction_record or {}).get('diagnostics') or {})
    if move_transaction is not None and move_transaction.active:
        # Idempotent: the default publish path already compensated; a custom
        # publish seam that refused without compensating is caught here.
        diagnostics.setdefault('move_recovery', move_transaction.abort(stage='publish_transaction'))
    move_recovery = diagnostics.get('move_recovery')
    top_diagnostics = {
        'reason': reason_of(transaction, fallback='publish_transaction_failed'),
        'message': message_of(transaction),
        'namespace_residue': namespace_residue(namespace_patch),
        'runtime_residue': runtime_residue(runtime_mount),
        'publish_transaction_diagnostics': diagnostics,
        **not_published_diagnostics(
            lease_or_lifecycle_written=bool(
                diagnostics.get('lease_or_lifecycle_written', False)
            )
        ),
    }
    if move_recovery is not None:
        top_diagnostics['move_recovery'] = move_recovery
    return stage_result(
        'blocked' if status_of(transaction) == 'blocked' else 'failed',
        'publish_transaction',
        old_graph,
        target_graph,
        plan,
        namespace_patch=namespace_patch,
        runtime_mount=runtime_mount,
        publish_transaction=transaction,
        diagnostics=top_diagnostics,
    )


def _finalize_move_transaction(move_transaction):
    if move_transaction is None or not move_transaction.active:
        return None
    return move_transaction.commit()


__all__ = [
    'move_recovery_blocked_result',
    'namespace_patch_failed',
    'publish_failed',
    'publish_stage',
    'runtime_mount_failed',
]
