from __future__ import annotations

from agents.config_identity import project_config_identity_payload
from ccbd.reload_apply_graph import build_reload_service_graph
from ccbd.reload_apply_namespace import (
    apply_namespace_patch,
    current_namespace,
    replace_agent_namespace_patch_result,
    topology_for,
)
from ccbd.reload_apply_plan import plan_blocked_result, plan_blocker
from ccbd.reload_apply_results import noop_result, status_of
from ccbd.reload_apply_runtime import (
    PUBLISH_READY_RUNTIME_STATUSES,
    run_runtime_mount,
)
from ccbd.reload_apply_stages import (
    move_recovery_blocked_result,
    namespace_patch_failed,
    publish_stage,
    runtime_mount_failed,
)
from ccbd.reload_handoff import begin_reload_handoff, clear_reload_handoff
from ccbd.reload_move_recovery import move_recovery_fenced
from ccbd.reload_move_transaction import (
    arm_move_transaction,
    fault_namespace_patch_result,
    fault_runtime_mount_result,
)
from ccbd.reload_plan import build_reload_dry_run_plan
from ccbd.reload_runtime_move_checkpoint import dispatcher_transition_lock
from ccbd.reload_runtime_unload import pre_namespace_unload_blocker
from ccbd.reload_runtime_replace import pre_namespace_replace_blocker


def run_additive_reload_apply(
    app,
    new_config,
    *,
    lock_already_held: bool = False,
    current_namespace=None,
    apply_namespace_patch_fn=None,
    run_runtime_mount_fn=None,
    run_start_flow_fn=None,
    publish_transaction_fn=None,
    publish_graph_fn=None,
    update_lease_config_signature_fn=None,
    update_lifecycle_config_signature_fn=None,
    move_pane_journal_fn=None,
    prepare_move_authority_journal_fn=None,
):
    if lock_already_held:
        return _run_locked(
            app,
            new_config,
            current_namespace=current_namespace,
            apply_namespace_patch_fn=apply_namespace_patch_fn,
            run_runtime_mount_fn=run_runtime_mount_fn,
            run_start_flow_fn=run_start_flow_fn,
            publish_transaction_fn=publish_transaction_fn,
            publish_graph_fn=publish_graph_fn,
            update_lease_config_signature_fn=update_lease_config_signature_fn,
            update_lifecycle_config_signature_fn=update_lifecycle_config_signature_fn,
            move_pane_journal_fn=move_pane_journal_fn,
            prepare_move_authority_journal_fn=prepare_move_authority_journal_fn,
        )
    lock = getattr(app, 'start_maintenance_lock', None)
    if lock is None:
        return _run_locked(
            app,
            new_config,
            current_namespace=current_namespace,
            apply_namespace_patch_fn=apply_namespace_patch_fn,
            run_runtime_mount_fn=run_runtime_mount_fn,
            run_start_flow_fn=run_start_flow_fn,
            publish_transaction_fn=publish_transaction_fn,
            publish_graph_fn=publish_graph_fn,
            update_lease_config_signature_fn=update_lease_config_signature_fn,
            update_lifecycle_config_signature_fn=update_lifecycle_config_signature_fn,
            move_pane_journal_fn=move_pane_journal_fn,
            prepare_move_authority_journal_fn=prepare_move_authority_journal_fn,
        )
    with lock:
        return _run_locked(
            app,
            new_config,
            current_namespace=current_namespace,
            apply_namespace_patch_fn=apply_namespace_patch_fn,
            run_runtime_mount_fn=run_runtime_mount_fn,
            run_start_flow_fn=run_start_flow_fn,
            publish_transaction_fn=publish_transaction_fn,
            publish_graph_fn=publish_graph_fn,
            update_lease_config_signature_fn=update_lease_config_signature_fn,
            update_lifecycle_config_signature_fn=update_lifecycle_config_signature_fn,
            move_pane_journal_fn=move_pane_journal_fn,
            prepare_move_authority_journal_fn=prepare_move_authority_journal_fn,
        )


def _run_locked(
    app,
    new_config,
    *,
    current_namespace,
    apply_namespace_patch_fn,
    run_runtime_mount_fn,
    run_start_flow_fn,
    publish_transaction_fn,
    publish_graph_fn,
    update_lease_config_signature_fn,
    update_lifecycle_config_signature_fn,
    move_pane_journal_fn=None,
    prepare_move_authority_journal_fn=None,
):
    old_graph = app.current_service_graph()
    namespace, namespace_diagnostics = current_namespace_for_apply(app, current_namespace)
    plan = _dry_run_plan(app, old_graph, new_config, namespace)
    blocker = plan_blocker(plan)
    if blocker is None:
        blocker = pre_namespace_unload_blocker(app, old_graph, plan)
    if blocker is None:
        blocker = pre_namespace_replace_blocker(app, old_graph, plan)
    if blocker is not None:
        return plan_blocked_result(
            old_graph,
            plan,
            blocker,
            namespace_diagnostics=namespace_diagnostics,
        )
    if str(plan.get('plan_class') or '') == 'no_change':
        return noop_result(old_graph, plan)
    fenced = move_recovery_fenced(app.paths)
    if fenced is not None:
        return move_recovery_blocked_result(old_graph, plan, fenced)

    handoff = begin_reload_handoff(app, target_config_identity=project_config_identity_payload(new_config))
    transaction = None
    try:
        target_graph = build_reload_service_graph(app, new_config)
        transaction, arm_failure = arm_move_transaction(
            app,
            old_graph,
            target_graph,
            plan,
            namespace,
            move_pane_journal_fn=move_pane_journal_fn,
            prepare_move_authority_journal_fn=prepare_move_authority_journal_fn,
        )
        if arm_failure is not None:
            return arm_failure
        stage_kwargs = dict(
            current_namespace=namespace,
            apply_namespace_patch_fn=apply_namespace_patch_fn,
            run_runtime_mount_fn=run_runtime_mount_fn,
            run_start_flow_fn=run_start_flow_fn,
            publish_transaction_fn=publish_transaction_fn,
            publish_graph_fn=publish_graph_fn,
            update_lease_config_signature_fn=update_lease_config_signature_fn,
            update_lifecycle_config_signature_fn=update_lifecycle_config_signature_fn,
        )
        if transaction is not None and transaction.active:
            # The old graph's transition lock serializes the whole move: no
            # wake, sleep, claim or delivery observes a half-moved pair, and
            # compensation runs under the same lock. Re-entrant for the
            # runtime stage's own acquisition.
            with dispatcher_transition_lock(app):
                return _staged_apply(
                    app,
                    old_graph,
                    new_config,
                    target_graph,
                    plan,
                    transaction,
                    **stage_kwargs,
                )
        return _staged_apply(
            app,
            old_graph,
            new_config,
            target_graph,
            plan,
            transaction,
            **stage_kwargs,
        )
    except BaseException:
        if transaction is not None and transaction.active:
            # Idempotent: a settled transaction (committed or already
            # compensated) reports its recorded summary instead of undoing.
            transaction.abort(stage='unhandled_exception')
        raise
    finally:
        if handoff is not None:
            clear_reload_handoff(app)


def _staged_apply(
    app,
    old_graph,
    new_config,
    target_graph,
    plan,
    transaction,
    *,
    current_namespace,
    apply_namespace_patch_fn,
    run_runtime_mount_fn,
    run_start_flow_fn,
    publish_transaction_fn,
    publish_graph_fn,
    update_lease_config_signature_fn,
    update_lifecycle_config_signature_fn,
):
    active = transaction is not None and transaction.active
    move_recovery = None
    if active:
        fault = transaction.fault('before_namespace_patch')
        if fault is not None:
            namespace_patch = fault_namespace_patch_result(fault)
            return namespace_patch_failed(
                old_graph,
                target_graph,
                plan,
                namespace_patch,
                move_recovery=transaction.abort(stage='namespace_patch'),
            )
        transaction.mark_stage('prepared')
        namespace_patch = _namespace_patch_stage(
            app,
            old_graph,
            new_config,
            plan,
            apply_namespace_patch_fn,
            move_pane_journal=transaction.pane_journal,
        )
        fault = transaction.fault('after_namespace_patch')
        if fault is not None:
            namespace_patch = fault_namespace_patch_result(fault)
    else:
        namespace_patch = _namespace_patch_stage(
            app,
            old_graph,
            new_config,
            plan,
            apply_namespace_patch_fn,
        )
    if status_of(namespace_patch) != 'applied':
        if active:
            move_recovery = transaction.abort(stage='namespace_patch')
        return namespace_patch_failed(
            old_graph,
            target_graph,
            plan,
            namespace_patch,
            move_recovery=move_recovery,
        )
    if active:
        transaction.mark_stage('namespace_patched')
    runtime_mount = run_runtime_mount(
        app,
        target_graph,
        old_graph=old_graph,
        namespace=current_namespace,
        namespace_patch=namespace_patch,
        run_runtime_mount_fn=run_runtime_mount_fn,
        run_start_flow_fn=run_start_flow_fn,
        authority_journal=transaction.authority_journal if active else None,
    )
    move_recovery = None
    if active:
        fault = transaction.fault('after_runtime_mount')
        if fault is not None:
            runtime_mount = fault_runtime_mount_result(fault)
    if status_of(runtime_mount) not in PUBLISH_READY_RUNTIME_STATUSES:
        if active:
            move_recovery = transaction.abort(stage='runtime_mount')
        return runtime_mount_failed(
            old_graph,
            target_graph,
            plan,
            namespace_patch,
            runtime_mount,
            move_recovery=move_recovery,
        )
    if active:
        transaction.mark_stage('runtime_updated')
    return publish_stage(
        app,
        old_graph,
        target_graph,
        plan,
        namespace=current_namespace,
        namespace_patch=namespace_patch,
        runtime_mount=runtime_mount,
        publish_transaction_fn=publish_transaction_fn,
        publish_graph_fn=publish_graph_fn,
        update_lease_config_signature_fn=update_lease_config_signature_fn,
        update_lifecycle_config_signature_fn=update_lifecycle_config_signature_fn,
        move_transaction=transaction,
    )


def current_namespace_for_apply(app, provided_namespace):
    return current_namespace(app, provided_namespace)


def _dry_run_plan(app, old_graph, new_config, namespace):
    return build_reload_dry_run_plan(
        old_graph.config,
        new_config,
        current_config_identity=old_graph.config_identity,
        project_id=getattr(app, 'project_id', None),
        current_namespace=namespace,
    )


def _namespace_patch_stage(app, old_graph, new_config, plan, apply_namespace_patch_fn, move_pane_journal=None):
    if str(plan.get('plan_class') or '') == 'replace_agent':
        return replace_agent_namespace_patch_result(old_graph, plan)
    kwargs = {'move_pane_journal': move_pane_journal} if move_pane_journal is not None else {}
    return apply_namespace_patch(
        app,
        plan=plan,
        old_topology=topology_for(app, old_graph.config),
        new_topology=topology_for(app, new_config),
        apply_namespace_patch_fn=apply_namespace_patch_fn,
        **kwargs,
    )


__all__ = ['current_namespace_for_apply', 'run_additive_reload_apply']
