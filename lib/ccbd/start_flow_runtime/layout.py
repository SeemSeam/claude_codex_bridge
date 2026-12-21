from __future__ import annotations

from cli.services.tmux_cleanup_history import TmuxCleanupHistoryStore
from cli.services.tmux_project_cleanup import ProjectTmuxCleanupSummary
from cli.services.tmux_start_layout import TmuxStartLayout


def prepare_start_layout(
    deps,
    context,
    *,
    config,
    targets: tuple[str, ...],
    layout_plan=None,
    tmux_backend=None,
    root_pane_id: str | None = None,
    window_name: str | None = None,
) -> TmuxStartLayout:
    return deps.prepare_start_layout_impl(
        context,
        config=config,
        targets=targets,
        layout_plan=layout_plan,
        tmux_backend=tmux_backend,
        root_pane_id=root_pane_id,
        window_name=window_name,
        inside_tmux_fn=deps.inside_tmux_impl,
        prepare_tmux_start_layout_fn=deps.prepare_tmux_start_layout_fn,
    )


def session_root_pane(
    deps,
    backend,
    session_name: str | None,
    *,
    workspace_window_name: str | None = None,
) -> str | None:
    return deps.session_root_pane_impl(
        backend,
        session_name,
        workspace_window_name=workspace_window_name,
    )


def cleanup_start_tmux_orphans(
    deps,
    *,
    project_id: str,
    paths,
    active_panes_by_socket: dict[str | None, list[str]],
    project_socket_active_panes: list[str],
    tmux_socket_path: str | None,
    clock,
    protected_panes_by_socket: dict[str | None, tuple[str, ...]] | None = None,
) -> tuple[ProjectTmuxCleanupSummary, ...]:
    if protected_panes_by_socket:
        # A worker pane is never an orphan. The project socket's active set is
        # rebuilt from the project panes alone, so it is extended there.
        active_panes_by_socket = dict(active_panes_by_socket)
        project_socket_active_panes = list(project_socket_active_panes)
        for socket, panes in protected_panes_by_socket.items():
            if (
                socket is not None
                and tmux_socket_path is not None
                and deps.same_tmux_socket_path_fn(socket, tmux_socket_path)
            ):
                project_socket_active_panes.extend(panes)
            else:
                active_panes_by_socket[socket] = [*(active_panes_by_socket.get(socket) or ()), *panes]
    return deps.cleanup_start_tmux_orphans_impl(
        project_id=project_id,
        paths=paths,
        active_panes_by_socket=active_panes_by_socket,
        project_socket_active_panes=project_socket_active_panes,
        tmux_socket_path=tmux_socket_path,
        clock=clock,
        cleanup_project_tmux_orphans_by_socket_fn=deps.cleanup_project_tmux_orphans_by_socket_fn,
        tmux_cleanup_history_store_cls=deps.tmux_cleanup_history_store_cls or TmuxCleanupHistoryStore,
    )


__all__ = ['cleanup_start_tmux_orphans', 'prepare_start_layout', 'session_root_pane']
