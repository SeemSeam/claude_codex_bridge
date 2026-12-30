from __future__ import annotations

import inspect

from ccbd.services.start_policy import CcbdStartPolicy, recovery_start_options as recovery_start_options_impl

from .request_guard import lifecycle_is_stopping


def persist_start_policy(
    app,
    *,
    auto_permission: bool,
    recovery_restore: bool = True,
    source: str = 'start_command',
) -> None:
    app.start_policy_store.save(
        CcbdStartPolicy(
            project_id=app.project_id,
            auto_permission=bool(auto_permission),
            recovery_restore=bool(recovery_restore),
            last_started_at=app.clock(),
            source=str(source or 'start_command'),
        )
    )


def recovery_start_options(app) -> tuple[bool, bool]:
    return recovery_start_options_impl(_load_start_policy(app))


def _load_start_policy(app) -> CcbdStartPolicy | None:
    try:
        return app.start_policy_store.load()
    except Exception:
        return None


def mount_agent_from_policy(app, agent_name: str) -> None:
    if _background_recovery_suspended(app):
        return
    policy = _load_start_policy(app)
    if policy is None:
        return
    restore, auto_permission = recovery_start_options_impl(policy)
    # No interactive layout is prepared, but the flow still binds the agent to
    # its exact preallocated topology pane (rediscovered read-only) and never
    # relabels a legacy pane; a failed mount stays failed until supervision
    # recovers it, so dispatch never revives it as binding-less idle.
    _start_runtime_supervisor(
        app,
        agent_names=(agent_name,),
        restore=restore,
        auto_permission=auto_permission,
        cleanup_tmux_orphans=False,
        interactive_tmux_layout=False,
        background_maintenance=True,
    )


def remount_project_from_policy(app, reason: str) -> None:
    if _background_recovery_suspended(app):
        return
    # A graceful stop clears this policy. A stale pane discovered during the next daemon
    # bootstrap cannot authorize a cold relaunch ahead of the explicit start request.
    policy = _load_start_policy(app)
    if policy is None:
        return
    restore, auto_permission = recovery_start_options_impl(policy)
    reason_text = str(reason or '').strip()
    _start_runtime_supervisor(
        app,
        agent_names=tuple(app.config.agents),
        restore=restore,
        auto_permission=auto_permission,
        cleanup_tmux_orphans=False,
        interactive_tmux_layout=True,
        recreate_namespace=not reason_text.startswith('pane_recovery:'),
        reflow_workspace=reason_text.startswith('pane_recovery:'),
        recreate_reason=reason_text,
        background_maintenance=True,
    )


def _start_runtime_supervisor(app, **kwargs) -> object:
    start_fn = app.runtime_supervisor.start
    try:
        signature = inspect.signature(start_fn)
    except (TypeError, ValueError):
        signature = None
    if signature is not None and not any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    ):
        kwargs = {
            key: value
            for key, value in kwargs.items()
            if key in signature.parameters
        }
    return start_fn(**kwargs)


def _background_recovery_suspended(app) -> bool:
    try:
        lifecycle = app.lifecycle_store.load()
    except Exception:
        return False
    return lifecycle_is_stopping(lifecycle)


__all__ = [
    'mount_agent_from_policy',
    'persist_start_policy',
    'recovery_start_options',
    'remount_project_from_policy',
]
