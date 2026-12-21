from __future__ import annotations

from ccbd.reload_move_transaction import MoveFaultInjectionError, MoveTransaction
from ccbd.reload_transaction_context import TransactionContext
from ccbd.reload_transaction_models import ReloadPublishTransactionResult
from ccbd.reload_transaction_records import record
from ccbd.reload_transaction_results import failed_result, published_result
from ccbd.reload_transaction_signature_rollback import (
    fence_incomplete_signature_rollback,
    rollback_signatures,
)


def publication_outcome(app, old_graph, new_graph) -> str:
    """Classify publication against the explicit graph swap commit point.

    ``unpublished`` — the old graph is still authoritative, compensation owns
    every transaction write. ``committed`` — the graph reference was swapped;
    predecessor authority, checkpoints and signatures are never restored.
    ``unresolved`` — neither holds; nothing may be speculatively undone and the
    recovery fence must preserve the evidence.
    """
    current = getattr(app, 'service_graph', None)
    if current is not None and new_graph is not None and current is new_graph:
        return 'committed'
    if old_graph is not None and current is old_graph:
        return 'unpublished'
    return 'unresolved'


def publish_or_rollback(
    app,
    new_graph,
    context: TransactionContext,
    *,
    namespace_epoch: int | None,
    expected_generation: int,
    publish_graph_fn,
    lease,
    lifecycle,
    namespace_signature: dict[str, object] | None = None,
    old_graph=None,
    move_transaction: MoveTransaction | None = None,
) -> ReloadPublishTransactionResult:
    try:
        fault = move_transaction.fault('before_graph_swap') if move_transaction is not None else None
        if fault is not None:
            raise MoveFaultInjectionError('before_graph_swap', fault)
        publisher = publish_graph_fn or (lambda graph: app.publish_service_graph(graph))
        publisher(new_graph)
    except Exception as exc:
        return _publish_failed(
            app,
            new_graph,
            context,
            exc,
            namespace_epoch=namespace_epoch,
            expected_generation=expected_generation,
            publish_graph_fn=publish_graph_fn,
            lease=lease,
            lifecycle=lifecycle,
            namespace_signature=namespace_signature,
            old_graph=old_graph,
            move_transaction=move_transaction,
        )
    move_recovery = _commit_move_transaction(move_transaction)
    return published_result(
        new_graph=new_graph,
        lease=record(lease),
        lifecycle=record(lifecycle),
        namespace_signature_handoff=namespace_signature,
        move_recovery=move_recovery,
        **context.result_kwargs(),
    )


def _publish_failed(
    app,
    new_graph,
    context: TransactionContext,
    error: Exception,
    *,
    namespace_epoch: int | None,
    expected_generation: int,
    publish_graph_fn=None,
    lease=None,
    lifecycle=None,
    namespace_signature: dict[str, object] | None = None,
    old_graph=None,
    move_transaction: MoveTransaction | None = None,
) -> ReloadPublishTransactionResult:
    outcome = publication_outcome(app, old_graph, new_graph)
    if outcome == 'committed':
        # The swap happened: finish as committed, never restore predecessor
        # authority, checkpoints or signatures. The late exception is evidence.
        move_recovery = _commit_move_transaction(move_transaction)
        return published_result(
            new_graph=new_graph,
            lease=record(lease) if lease is not None else record(app.mount_manager.load_state()),
            lifecycle=record(lifecycle) if lifecycle is not None else record(app.lifecycle_store.load()),
            namespace_signature_handoff=namespace_signature,
            move_recovery=move_recovery,
            commit_exception={'error_type': type(error).__name__, 'error': str(error)},
            **context.result_kwargs(),
        )
    if outcome == 'unresolved':
        move_recovery = _fence_unresolved(move_transaction, app, context, error)
        return failed_result(
            'publication_unresolved',
            error,
            lease=record(app.mount_manager.load_state()),
            lifecycle=record(app.lifecycle_store.load()),
            lease_or_lifecycle_written=True,
            namespace_signature_handoff=namespace_signature,
            move_recovery=move_recovery,
            publish_outcome='unresolved',
            **context.result_kwargs(),
        )
    reason = 'move_fault_injection' if isinstance(error, MoveFaultInjectionError) else 'service_graph_publish_failed'
    rollback = rollback_signatures(
        app,
        context.old_config_signature,
        namespace_epoch=namespace_epoch,
        expected_generation=expected_generation,
        rollback_lease=True,
        rollback_lifecycle=True,
        namespace_handoff=namespace_signature,
    )
    if rollback['lease'] is not None:
        app.lease = rollback['lease']
    move_recovery = _abort_move_transaction(app, move_transaction, stage='graph_publish', signatures=rollback)
    if move_recovery is None and not rollback['complete']:
        # No move journal abort to escalate the fence: an incomplete rollback
        # (namespace state unverified or conflicting) must fence on demand.
        move_recovery = fence_incomplete_signature_rollback(
            app,
            old_config_signature=context.old_config_signature or '',
            target_config_signature=context.new_config_signature or '',
            stage='graph_publish',
            rollback=rollback,
        )
    return failed_result(
        reason,
        error,
        lease=record(app.mount_manager.load_state()),
        lifecycle=record(app.lifecycle_store.load()),
        lease_or_lifecycle_written=not rollback['complete'],
        signature_rollback=rollback,
        move_recovery=move_recovery,
        **context.result_kwargs(),
    )


def _commit_move_transaction(move_transaction: MoveTransaction | None) -> dict[str, object] | None:
    if move_transaction is None or not move_transaction.active:
        return None
    return move_transaction.commit()


def _abort_move_transaction(
    app,
    move_transaction: MoveTransaction | None,
    *,
    stage: str,
    signatures: dict[str, object] | None,
) -> dict[str, object] | None:
    if move_transaction is None or not move_transaction.active:
        return None
    return move_transaction.abort(stage=stage, signatures=signatures)


def _fence_unresolved(
    move_transaction: MoveTransaction | None,
    app,
    context: TransactionContext,
    error: Exception,
) -> dict[str, object]:
    if move_transaction is not None and move_transaction.active:
        return move_transaction.fence(
            stage='graph_publish',
            reason='publication_unresolved',
            summaries={'error_type': type(error).__name__, 'error': str(error)},
        )
    from ccbd.reload_move_recovery import fence_move_publication

    return fence_move_publication(
        app,
        old_config_signature=context.old_config_signature or '',
        target_config_signature=context.new_config_signature or '',
        stage='graph_publish',
        reason='publication_unresolved',
        summaries={'error_type': type(error).__name__, 'error': str(error)},
    )


__all__ = ['publication_outcome', 'publish_or_rollback']
