from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass

from ccbd.reload_move_transaction import MoveFaultInjectionError
from ccbd.reload_transaction_context import (
    TransactionContext,
    transaction_context,
)
from ccbd.reload_transaction_models import ReloadPublishTransactionResult
from ccbd.reload_transaction_preflight import initial_failure
from ccbd.reload_transaction_publish import publish_or_rollback
from ccbd.reload_transaction_records import record
from ccbd.reload_transaction_results import failed_result
from ccbd.reload_transaction_signature import (
    assert_current_lease_signature_handoff,
    assert_mounted_lifecycle_signature_handoff,
    expected_generation,
    update_current_lease_config_signature,
    update_mounted_lifecycle_config_signature,
)
from ccbd.reload_transaction_signature_rollback import (
    fence_incomplete_signature_rollback,
    rollback_signatures,
)
from ccbd.services.project_namespace_runtime.layout_signature import (
    advance_namespace_layout_signature,
)


@dataclass(frozen=True)
class _SignatureWriteResult:
    lease: object | None = None
    lifecycle: object | None = None
    namespace: dict[str, object] | None = None
    failure: ReloadPublishTransactionResult | None = None


def publish_additive_reload_transaction(
    app,
    new_graph,
    *,
    namespace,
    namespace_patch_result,
    runtime_mount_result,
    update_lease_config_signature_fn=None,
    update_lifecycle_config_signature_fn=None,
    publish_graph_fn=None,
    move_transaction=None,
) -> ReloadPublishTransactionResult:
    old_graph = app.current_service_graph()
    context = transaction_context(
        old_graph,
        new_graph,
        namespace_patch_result,
        runtime_mount_result,
    )
    failure = initial_failure(
        app,
        context,
        namespace_patch_result,
        runtime_mount_result,
    )
    if failure is not None:
        return _precommit_failed(
            app,
            failure,
            stage='publish_preflight',
            move_transaction=move_transaction,
        )
    if move_transaction is not None:
        fault = move_transaction.fault('before_signatures')
        if fault is not None:
            return _signatures_fault_failed(
                app,
                context,
                fault,
                namespace_epoch=getattr(namespace, 'namespace_epoch', None),
                move_transaction=move_transaction,
            )

    generation = expected_generation(app)
    assert generation is not None
    namespace_epoch = getattr(namespace, 'namespace_epoch', None)
    signatures = _write_signatures(
        app,
        context,
        namespace_epoch=namespace_epoch,
        expected_generation=generation,
        update_lease_config_signature_fn=update_lease_config_signature_fn,
        update_lifecycle_config_signature_fn=update_lifecycle_config_signature_fn,
        move_transaction=move_transaction,
    )
    if signatures.failure is not None:
        return signatures.failure
    namespace_handoff = _write_namespace_signature(
        app,
        context,
        namespace=namespace,
        old_graph=old_graph,
        new_graph=new_graph,
        namespace_epoch=namespace_epoch,
        expected_generation=generation,
        move_transaction=move_transaction,
    )
    if namespace_handoff.failure is not None:
        return namespace_handoff.failure
    return publish_or_rollback(
        app,
        new_graph,
        context,
        namespace_epoch=namespace_epoch,
        expected_generation=generation,
        publish_graph_fn=publish_graph_fn,
        lease=signatures.lease,
        lifecycle=signatures.lifecycle,
        namespace_signature=namespace_handoff.namespace,
        old_graph=old_graph,
        move_transaction=move_transaction,
    )


def _precommit_failed(
    app,
    failure: ReloadPublishTransactionResult,
    *,
    stage: str,
    move_transaction=None,
) -> ReloadPublishTransactionResult:
    """A publish-path refusal after the journals were armed rolls them back."""
    move_recovery = _abort_move_transaction(app, move_transaction, stage=stage)
    if move_recovery is not None:
        failure.diagnostics['move_recovery'] = move_recovery
    return failure


def _signatures_fault_failed(
    app,
    context: TransactionContext,
    fault: dict[str, object],
    *,
    namespace_epoch: int | None,
    move_transaction=None,
) -> ReloadPublishTransactionResult:
    error = MoveFaultInjectionError(str(fault.get('fault_stage') or 'before_signatures'), fault)
    rollback = rollback_signatures(
        app,
        context.old_config_signature,
        namespace_epoch=namespace_epoch,
        expected_generation=_fallback_generation(app),
        rollback_lease=False,
        rollback_lifecycle=False,
    )
    move_recovery = _abort_move_transaction(app, move_transaction, stage='before_signatures', signatures=rollback)
    return failed_result(
        'move_fault_injection',
        error,
        lease=record(app.mount_manager.load_state()),
        lifecycle=record(app.lifecycle_store.load()),
        lease_or_lifecycle_written=False,
        signature_rollback=rollback,
        move_recovery=move_recovery,
        **context.result_kwargs(),
    )


def _fallback_generation(app):
    from ccbd.reload_transaction_signature import expected_generation as _expected

    try:
        return _expected(app) or 0
    except Exception:
        return 0


def _write_signatures(
    app,
    context: TransactionContext,
    *,
    namespace_epoch: int | None,
    expected_generation: int,
    update_lease_config_signature_fn,
    update_lifecycle_config_signature_fn,
    move_transaction=None,
) -> _SignatureWriteResult:
    lease = None
    lifecycle = None
    try:
        lease = (update_lease_config_signature_fn or update_current_lease_config_signature)(
            app,
            context.new_config_signature,
            expected_generation=expected_generation,
        )
        lifecycle = _update_lifecycle_signature(
            app,
            context,
            namespace_epoch=namespace_epoch,
            expected_generation=expected_generation,
            update_lifecycle_config_signature_fn=update_lifecycle_config_signature_fn,
        )
    except Exception as exc:
        return _signature_write_failed(
            app,
            context,
            exc,
            namespace_epoch=namespace_epoch,
            expected_generation=expected_generation,
            rollback_lease=lease is not None,
            rollback_lifecycle=lifecycle is not None,
            move_transaction=move_transaction,
        )
    app.lease = lease
    if move_transaction is not None:
        move_transaction.note_signatures()
    return _SignatureWriteResult(lease=lease, lifecycle=lifecycle)


def _write_namespace_signature(
    app,
    context: TransactionContext,
    *,
    namespace,
    old_graph,
    new_graph,
    namespace_epoch: int | None,
    expected_generation: int,
    move_transaction=None,
) -> _SignatureWriteResult:
    """Final guarded durable handoff before the graph swap commit point.

    Structural reloads change the live namespace topology without touching its
    persisted ``layout_signature``; without this write the next foreground start
    reads a stale signature and recreates the namespace, killing workers. The
    write happens only when the effective target topology signature differs
    from the old graph's; unchanged topology, view-only and maintenance-only
    publications skip it.
    """
    controller = getattr(app, 'project_namespace', None)
    old_topology_signature = _topology_signature(old_graph)
    target_topology_signature = _topology_signature(new_graph)
    if controller is None:
        return _SignatureWriteResult(namespace=_skipped_handoff('namespace_controller_missing'))
    if not target_topology_signature:
        return _SignatureWriteResult(namespace=_skipped_handoff('target_topology_signature_missing'))
    if target_topology_signature == old_topology_signature:
        return _SignatureWriteResult(namespace=_skipped_handoff('topology_signature_unchanged'))
    try:
        handoff = advance_namespace_layout_signature(
            controller,
            namespace=namespace,
            old_signature=old_topology_signature,
            target_signature=target_topology_signature,
            guard=_namespace_handoff_guard(app, expected_generation),
        )
    except Exception as exc:
        handoff = {
            'attempted': True,
            'written': False,
            'idempotent': False,
            'complete': False,
            'reason': 'namespace_signature_handoff_error',
            'message': str(exc),
            'error_type': type(exc).__name__,
            'error': str(exc),
            'old_signature': old_topology_signature,
            'target_signature': target_topology_signature,
            'previous_signature': None,
            'write_attempted_at': None,
            'predecessor': None,
            'successor': None,
        }
    if handoff.get('complete'):
        return _SignatureWriteResult(namespace=handoff)
    return _namespace_signature_write_failed(
        app,
        context,
        handoff,
        namespace_epoch=namespace_epoch,
        expected_generation=expected_generation,
        move_transaction=move_transaction,
    )


def _namespace_signature_write_failed(
    app,
    context: TransactionContext,
    handoff: dict[str, object],
    *,
    namespace_epoch: int | None,
    expected_generation: int,
    move_transaction=None,
) -> _SignatureWriteResult:
    # The namespace write participates in rollback whenever it was attempted,
    # not only when it was provably written: the persisted record is the only
    # authority for whether an ambiguous save landed, and the restore classifies
    # already-restored / restorable / conflict without overwriting.
    rollback = rollback_signatures(
        app,
        context.old_config_signature,
        namespace_epoch=namespace_epoch,
        expected_generation=expected_generation,
        rollback_lease=True,
        rollback_lifecycle=True,
        namespace_handoff=handoff if handoff.get('write_attempted_at') else None,
    )
    move_recovery = _abort_move_transaction(app, move_transaction, stage='namespace_signature', signatures=rollback)
    if move_recovery is None and not rollback['complete']:
        move_recovery = fence_incomplete_signature_rollback(
            app,
            old_config_signature=context.old_config_signature or '',
            target_config_signature=context.new_config_signature or '',
            stage='namespace_signature',
            rollback=rollback,
        )
    failure = failed_result(
        'namespace_signature_handoff_failed',
        _namespace_handoff_error(handoff),
        lease=record(app.mount_manager.load_state()),
        lifecycle=record(app.lifecycle_store.load()),
        lease_or_lifecycle_written=not rollback['complete'],
        signature_rollback=rollback,
        namespace_signature_handoff=handoff,
        move_recovery=move_recovery,
        **context.result_kwargs(),
    )
    return _SignatureWriteResult(failure=failure)


def _namespace_handoff_guard(app, expected_generation: int):
    """Reload ownership serialization plus the existing holder checks.

    The namespace signature replace runs under the same startup lock as the
    lease and lifecycle signature writes, re-asserting that this daemon still
    holds the lease and the mounted lifecycle before mutating persisted state.
    """

    @contextmanager
    def _guard():
        ownership_guard = getattr(app, 'ownership_guard', None)
        if ownership_guard is None:
            yield
            return
        with ownership_guard.startup_lock():
            assert_current_lease_signature_handoff(app, expected_generation=expected_generation)
            assert_mounted_lifecycle_signature_handoff(app, expected_generation=expected_generation)
            yield

    return _guard


def _topology_signature(graph) -> str | None:
    config = getattr(graph, 'config', None)
    value = getattr(config, 'topology_signature', None)
    return str(value or '').strip() or None


def _skipped_handoff(skip_reason: str) -> dict[str, object]:
    return {
        'attempted': False,
        'written': False,
        'idempotent': False,
        'complete': True,
        'reason': None,
        'message': None,
        'skip_reason': skip_reason,
        'error_type': None,
        'error': None,
        'old_signature': None,
        'target_signature': None,
        'previous_signature': None,
        'write_attempted_at': None,
        'predecessor': None,
        'successor': None,
    }


def _namespace_handoff_error(handoff: dict[str, object]) -> Exception:
    reason = str(handoff.get('reason') or 'namespace_signature_handoff_failed')
    detail = str(handoff.get('message') or handoff.get('error') or '').strip()
    return RuntimeError(f'{reason}: {detail}' if detail else reason)


def _update_lifecycle_signature(
    app,
    context: TransactionContext,
    *,
    namespace_epoch: int | None,
    expected_generation: int,
    update_lifecycle_config_signature_fn,
):
    updater = update_lifecycle_config_signature_fn or update_mounted_lifecycle_config_signature
    return updater(
        app,
        context.new_config_signature,
        namespace_epoch=namespace_epoch,
        expected_generation=expected_generation,
    )


def _signature_write_failed(
    app,
    context: TransactionContext,
    error: Exception,
    *,
    namespace_epoch: int | None,
    expected_generation: int,
    rollback_lease: bool,
    rollback_lifecycle: bool,
    move_transaction=None,
) -> _SignatureWriteResult:
    rollback = rollback_signatures(
        app,
        context.old_config_signature,
        namespace_epoch=namespace_epoch,
        expected_generation=expected_generation,
        rollback_lease=rollback_lease,
        rollback_lifecycle=rollback_lifecycle,
    )
    move_recovery = _abort_move_transaction(app, move_transaction, stage='signature_write', signatures=rollback)
    failure = failed_result(
        'signature_handoff_failed',
        error,
        lease=record(app.mount_manager.load_state()),
        lifecycle=record(app.lifecycle_store.load()),
        lease_or_lifecycle_written=not rollback['complete'],
        signature_rollback=rollback,
        move_recovery=move_recovery,
        **context.result_kwargs(),
    )
    return _SignatureWriteResult(failure=failure)


def _abort_move_transaction(
    app,
    move_transaction,
    *,
    stage: str,
    signatures: dict[str, object] | None = None,
) -> dict[str, object] | None:
    if move_transaction is None or not move_transaction.active:
        return None
    return move_transaction.abort(stage=stage, signatures=signatures)


__all__ = ['publish_additive_reload_transaction']
