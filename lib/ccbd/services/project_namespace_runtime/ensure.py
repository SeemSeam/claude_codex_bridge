from __future__ import annotations

from ccbd.reload_move_recovery import move_recovery_fenced

from .ensure_context import load_namespace_context, refresh_session_liveness
from .ensure_identity import prepare_namespace_root_pane
from .ensure_state import (
    build_created_namespace,
    force_recreate_namespace,
    persist_refreshed_namespace,
    recreate_for_layout_change,
)
from ccbd.services.project_namespace_pane import (
    inspect_project_namespace_pane,
    snapshot_project_namespace_panes,
)
from .materialize_topology import (
    existing_topology_agent_panes,
    existing_topology_cmd_pane,
    materialize_topology,
    refresh_topology_ui_for_project,
    repair_topology_sidebar_panes,
    topology_active_panes,
    topology_recreate_reason,
)


def ensure_project_namespace(
    controller,
    *,
    layout_signature: str | None = None,
    topology_plan=None,
    force_recreate: bool = False,
    recreate_reason: str | None = None,
    session_probe_timeout_s: float | None = None,
    terminal_size: tuple[int, int] | None = None,
) -> object:
    controller._layout.ccbd_dir.mkdir(parents=True, exist_ok=True)
    context = load_namespace_context(
        controller,
        layout_signature=layout_signature,
        topology_plan=topology_plan,
        recreate_reason=recreate_reason,
    )
    context = refresh_session_liveness(
        controller,
        context,
        timeout_s=session_probe_timeout_s,
    )
    fence = move_recovery_fenced(controller._layout)
    if fence is not None:
        # A durable move-recovery marker fences every destruction path below:
        # forced recreation, layout-signature recreation and topology
        # recreation all stay refused until authenticated reconciliation
        # clears the marker explicitly.
        return _move_recovery_fenced_namespace(controller, context, fence)
    setattr(controller, '_last_move_recovery_fence', None)
    setattr(controller, '_last_move_recovery_fence_cause', None)
    pane_records = (
        snapshot_project_namespace_panes(context.backend)
        if topology_plan is not None and context.session_is_alive and context.current is not None
        else None
    )

    if force_recreate:
        context = force_recreate_namespace(controller, context)
    context = recreate_for_layout_change(controller, context)
    if topology_plan is not None and context.session_is_alive and context.current is not None:
        reason = topology_recreate_reason(
            controller,
            context,
            topology_plan=topology_plan,
            pane_records=pane_records,
        )
        if reason == 'topology_sidebar_panes_changed':
            context, reason = _repair_sidebars_instead_of_recreate(
                controller,
                context,
                topology_plan=topology_plan,
                pane_records=pane_records,
                timeout_s=session_probe_timeout_s,
            )
        if reason is not None:
            context = force_recreate_namespace(
                controller,
                context.with_updates(recreate_cause=reason),
            )
            pane_records = None

    if context.session_is_alive and context.current is not None:
        if topology_plan is not None:
            agent_panes = existing_topology_agent_panes(
                controller,
                context,
                topology_plan=topology_plan,
                pane_records=pane_records,
                include_dead=True,
            )
            cmd_pane = existing_topology_cmd_pane(
                controller,
                context,
                topology_plan=topology_plan,
                pane_records=pane_records,
            )
            refresh_topology_ui_for_project(
                controller,
                context,
                topology_plan=topology_plan,
                timeout_s=session_probe_timeout_s,
                pane_records=pane_records,
            )
            setattr(controller, '_last_materialized_agent_panes', agent_panes)
            setattr(controller, '_last_materialized_cmd_pane', cmd_pane)
            setattr(
                controller,
                '_last_topology_active_panes',
                topology_active_panes(
                    controller,
                    context,
                    topology_plan=topology_plan,
                    pane_records=pane_records,
                ),
            )
            setattr(controller, '_last_topology_pane_records', pane_records)
        else:
            setattr(controller, '_last_materialized_agent_panes', {})
            setattr(controller, '_last_materialized_cmd_pane', None)
            setattr(controller, '_last_topology_active_panes', ())
            setattr(controller, '_last_topology_pane_records', {})
        return persist_refreshed_namespace(
            controller,
            context,
            timeout_s=session_probe_timeout_s,
        )

    epoch = context.current.namespace_epoch + 1 if context.current is not None else 1
    if topology_plan is not None:
        agent_panes, cmd_pane = materialize_topology(
            controller,
            context,
            topology_plan=topology_plan,
            epoch=epoch,
            terminal_size=terminal_size,
            timeout_s=session_probe_timeout_s,
        )
        pane_records = snapshot_project_namespace_panes(context.backend)
        if cmd_pane is None:
            cmd_pane = existing_topology_cmd_pane(
                controller,
                context,
                topology_plan=topology_plan,
                pane_records=pane_records,
                namespace_epoch=epoch,
            )
        setattr(controller, '_last_materialized_agent_panes', agent_panes)
        setattr(controller, '_last_materialized_cmd_pane', cmd_pane)
        setattr(
            controller,
            '_last_topology_active_panes',
            topology_active_panes(
                controller,
                context,
                topology_plan=topology_plan,
                pane_records=pane_records,
                namespace_epoch=epoch,
            ),
        )
        setattr(controller, '_last_topology_pane_records', pane_records)
        # topology materialize 成功即证明 Herdr 会话 socket 可用
        setattr(controller, '_last_namespace_socket_verified', True)
    else:
        verified = prepare_namespace_root_pane(
            controller,
            context,
            epoch=epoch,
            terminal_size=terminal_size,
            timeout_s=session_probe_timeout_s,
        )
        setattr(controller, '_last_namespace_socket_verified', bool(verified))
        setattr(controller, '_last_materialized_agent_panes', {})
        setattr(controller, '_last_materialized_cmd_pane', None)
        setattr(controller, '_last_topology_active_panes', ())
        setattr(controller, '_last_topology_pane_records', {})
    return build_created_namespace(
        controller,
        context,
        timeout_s=session_probe_timeout_s,
    )


def _move_recovery_fenced_namespace(controller, context, fence: dict) -> object:
    """Safe refusal while an unresolved move-recovery marker exists.

    The persisted namespace is returned unchanged: no kill_server, no layout
    or topology recreation, no state rewrite. Evidence stays preserved for
    authenticated reconciliation; the fence payload is surfaced on the
    controller for callers to report.
    """
    stage = str(fence.get('stage') or 'unknown')
    reason = str(fence.get('reason') or 'move_recovery_required')
    cause = f'move_recovery_fenced:{stage}:{reason}'
    loader = getattr(controller, 'load', None)
    current = loader() if callable(loader) else None
    if current is None:
        raise RuntimeError(
            f'{cause}: project namespace state is unavailable; '
            'namespace creation stays refused until the move recovery marker is reconciled'
        )
    setattr(controller, '_last_move_recovery_fence', dict(fence))
    setattr(controller, '_last_move_recovery_fence_cause', cause)
    return current


def _repair_sidebars_instead_of_recreate(
    controller,
    context,
    *,
    topology_plan,
    pane_records: dict | None,
    timeout_s: float | None,
) -> tuple[object, str | None]:
    """Repair dead sidebars narrowly instead of recreating the namespace.

    Returns the (possibly updated) context and the recreate reason after the
    repair attempt. Blocked windows never authorize destructive recovery: the
    namespace is kept as-is and the blocked condition is reported on the
    controller for callers to surface.
    """
    repair = repair_topology_sidebar_panes(
        controller,
        context,
        topology_plan=topology_plan,
        pane_records=pane_records,
        timeout_s=timeout_s,
    )
    if repair.repaired and pane_records is not None:
        for pane_id in repair.repaired:
            record = inspect_project_namespace_pane(context.backend, pane_id)
            if record is None:
                pane_records.pop(pane_id, None)
            else:
                pane_records[pane_id] = record
    reason: str | None = None
    if repair.repaired:
        reason = topology_recreate_reason(
            controller,
            context,
            topology_plan=topology_plan,
            pane_records=pane_records,
        )
    if repair.blocked_windows:
        blocked_cause = 'topology_sidebar_repair_blocked:' + ','.join(repair.blocked_windows)
        context = context.with_updates(
            recreate_cause=blocked_cause
            if not context.recreate_cause
            else f'{context.recreate_cause};{blocked_cause}',
        )
    setattr(
        controller,
        '_last_sidebar_repair',
        {
            'repaired': list(repair.repaired),
            'blocked_windows': list(repair.blocked_windows),
            'recreate_cause': context.recreate_cause if repair.blocked_windows else reason,
        },
    )
    return context, reason


__all__ = ['ensure_project_namespace']
