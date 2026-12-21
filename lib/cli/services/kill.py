from __future__ import annotations

from dataclasses import replace
from ccbd.services.project_namespace import ProjectNamespaceController
from ccbd.services.start_policy import CcbdStartPolicyStore
from ccbd.system import utc_now
from ccbd.socket_client import CcbdClient, CcbdClientError
from ccbd.worker_lifecycle import WORKER_NOT_SETTLED
from cli.context import CliContext
from cli.services.kill_runtime.agent_cleanup import (
    extra_agent_dir_names as _extra_agent_dir_names_impl,
    prepare_local_shutdown as _prepare_local_shutdown_impl,
)
from cli.services.kill_runtime.finalize import finalize_kill as _finalize_kill_impl
from cli.services.kill_runtime.lifecycle import destroy_project_namespace as _destroy_project_namespace_impl
from cli.services.kill_runtime.pid_cleanup import (
    collect_agent_pid_candidates as _collect_agent_pid_candidates_impl,
    collect_project_authority_pid_candidates as _collect_project_authority_pid_candidates_impl,
    collect_project_process_candidates as _collect_project_process_candidates_impl,
    path_within as _path_within_impl,
    pid_matches_project as _pid_matches_project_impl,
    read_proc_cmdline as _read_proc_cmdline_impl,
    read_proc_path as _read_proc_path_impl,
    remove_pid_files as _remove_pid_files_impl,
    terminate_runtime_pids as _terminate_runtime_pids_impl,
)
from cli.services.kill_runtime.remote import (
    await_remote_shutdown as _await_remote_shutdown_impl,
    request_remote_stop as _request_remote_stop_impl,
    resolve_shutdown_summary as _resolve_shutdown_summary_impl,
)
from cli.services.kill_runtime.reporting import (
    merge_cleanup_summaries as _merge_cleanup_summaries_impl,
    record_kill_report as _record_kill_report_impl,
    summary_from_stop_all_payload as _summary_from_stop_all_payload_impl,
    unsettled_worker_warnings as _unsettled_worker_warnings,
)
from cli.services.kill_runtime.worker_gate import unsettled_workers as _unsettled_workers_impl
from cli.kill_runtime.processes import is_pid_alive, terminate_pid_tree
from runtime_accelerator.config import accelerator_socket_path
from runtime_accelerator.ownership import recover_corrupt_runtime_accelerator_owner
from cli.models import ParsedKillCommand
from ccbd.models import LeaseHealth

from .daemon import (
    CcbdServiceError,
    KillSummary,
    connect_mounted_daemon,
    inspect_daemon,
    record_shutdown_intent,
    shutdown_daemon,
)
from .daemon_runtime.facade import SHUTDOWN_TIMEOUT_S as _DEF_SHUTDOWN_TIMEOUT_S
from .daemon_runtime.keeper import finalize_shutdown_lifecycle as _finalize_shutdown_lifecycle
from .daemon_runtime.keeper import keeper_pid as _keeper_pid
from .daemon_runtime.keeper import wait_for_keeper_exit as _wait_for_keeper_exit
from .daemon_runtime.processes import lease_pid as _lease_pid
from .daemon_runtime.processes import wait_for_pid_exit as _wait_for_pid_exit
from .maintenance import stop_maintenance_heartbeat_runner
from .cleanup import (
    cleanup_current_project_legacy_provider_caches,
    current_project_legacy_provider_cache_present,
)
from .tmux_cleanup_history import TmuxCleanupEvent, TmuxCleanupHistoryStore
from .tmux_project_cleanup import ProjectTmuxCleanupSummary, cleanup_project_tmux_orphans_by_socket
from .tmux_ui import set_tmux_ui_active
from workspace.git_worktree import prune_missing_worktrees_under
from workspace.reconcile import inspect_kill_worktrees

_STOP_ALL_TIMEOUT_S = 12.0


def kill_project(context: CliContext, command: ParsedKillCommand):
    try:
        stop_maintenance_heartbeat_runner(context, reason='kill')
    except Exception:
        pass
    control_plane_pid_candidates = _collect_project_authority_pid_candidates(context.project.project_root)
    remote_summary = _request_remote_stop(context, force=command.force)
    if remote_summary is not None and remote_summary.refused:
        # The daemon kept a busy worker's pane, and with it the project's tmux server.
        # Every local step below reaches that server, so its refusal ends the kill here.
        return remote_summary
    if not command.force and not (remote_summary is not None and remote_summary.state == 'unmounted'):
        # No daemon vouches for the workers: this client's own gate decides before anything is torn down.
        unsettled = _unsettled_workers(context)
        if unsettled:
            return KillSummary(
                project_id=context.project.project_id,
                state=WORKER_NOT_SETTLED,
                socket_path=str(context.paths.ccbd_socket_path),
                forced=False,
                runtime_warnings=_unsettled_worker_warnings(unsettled),
            )
    preparation = _prepare_local_shutdown(
        context,
        force=command.force,
        control_plane_pid_candidates=control_plane_pid_candidates,
    )
    _destroy_project_namespace(context, force=command.force)
    summary = _resolve_shutdown_summary(
        context,
        remote_summary=remote_summary,
        force=command.force,
        preparation=preparation,
    )
    accelerator_recovery = _recover_corrupt_accelerator_owner(context, force=command.force)
    final_summary = _finalize_kill(
        context,
        force=command.force,
        preparation=preparation,
        remote_summary=remote_summary,
        summary=summary,
    )
    runtime_actions = tuple(final_summary.runtime_actions)
    if accelerator_recovery.status == 'recovered':
        runtime_actions += (
            'recover_corrupt_runtime_accelerator_owner:'
            + ','.join(str(pid) for pid in accelerator_recovery.reclaimed_pids),
        )
    runtime_warnings = tuple(final_summary.runtime_warnings)
    if accelerator_recovery.warning:
        runtime_warnings += (accelerator_recovery.warning,)
    if runtime_actions or runtime_warnings:
        final_summary = replace(
            final_summary,
            runtime_actions=runtime_actions,
            runtime_warnings=runtime_warnings,
        )
    final_summary = _cleanup_legacy_provider_cache_after_kill(context, final_summary)
    if command.force:
        try:
            prune_missing_worktrees_under(context.project.project_root, context.paths.workspaces_dir)
        except Exception:
            pass
    guard_summary = inspect_kill_worktrees(context.project.project_root)
    if not guard_summary.warnings:
        return final_summary
    return replace(final_summary, worktree_warnings=tuple(guard_summary.warnings))


def _cleanup_legacy_provider_cache_after_kill(
    context: CliContext,
    summary: KillSummary,
) -> KillSummary:
    if summary.state != 'unmounted':
        return summary
    if not current_project_legacy_provider_cache_present(context.paths):
        return summary
    try:
        cleanup_summary = cleanup_current_project_legacy_provider_caches(
            context,
            measure_bytes=False,
        )
    except Exception as exc:
        warning = (
            'legacy Provider cache cleanup deferred after kill: '
            f'{type(exc).__name__}: {exc}'
        )
        return replace(
            summary,
            runtime_warnings=tuple(summary.runtime_warnings) + (warning,),
        )

    actions = tuple(summary.runtime_actions)
    deleted_cache_count = sum(
        1
        for item in cleanup_summary.actions
        if item.kind == 'legacy_project_cache'
    )
    if deleted_cache_count:
        actions += (
            f'cleanup_legacy_provider_cache:deleted={deleted_cache_count}',
        )
    warnings = tuple(summary.runtime_warnings)
    if cleanup_summary.skipped_count:
        warnings += (
            'legacy Provider cache cleanup preserved '
            f'{cleanup_summary.skipped_count} unsafe path(s)',
        )
    if actions == summary.runtime_actions and warnings == summary.runtime_warnings:
        return summary
    return replace(
        summary,
        runtime_actions=actions,
        runtime_warnings=warnings,
    )


def _recover_corrupt_accelerator_owner(context: CliContext, *, force: bool):
    socket_path = accelerator_socket_path(context.project.project_root)
    if socket_path is None:
        raise CcbdServiceError('runtime accelerator socket path is unavailable during kill')
    return recover_corrupt_runtime_accelerator_owner(
        context.project.project_root,
        socket_path=socket_path,
        force=force,
    )


def _request_remote_stop(context: CliContext, *, force: bool) -> KillSummary | None:
    return _request_remote_stop_impl(
        context,
        force=force,
        connect_mounted_daemon_fn=connect_mounted_daemon,
        record_shutdown_intent_fn=record_shutdown_intent,
        ccbd_client_cls=CcbdClient,
        summary_from_stop_all_payload_fn=_summary_from_stop_all_payload,
        stop_all_timeout_s=_STOP_ALL_TIMEOUT_S,
        service_error_cls=CcbdServiceError,
        client_error_cls=CcbdClientError,
    )


def _unsettled_workers(context: CliContext) -> dict[str, str]:
    return _unsettled_workers_impl(context)


def _prepare_local_shutdown(
    context: CliContext,
    *,
    force: bool,
    control_plane_pid_candidates: dict[int, list] | None = None,
):
    return _prepare_local_shutdown_impl(
        context,
        force=force,
        collect_agent_pid_candidates_fn=_collect_agent_pid_candidates,
        collect_project_authority_pid_candidates_fn=_collect_project_authority_pid_candidates,
        control_plane_pid_candidates=control_plane_pid_candidates,
    )


def _destroy_project_namespace(context: CliContext, *, force: bool) -> None:
    _destroy_project_namespace_impl(
        context,
        force=force,
        project_namespace_controller_cls=ProjectNamespaceController,
        start_policy_store_cls=CcbdStartPolicyStore,
    )


def _resolve_shutdown_summary(
    context: CliContext,
    *,
    remote_summary: KillSummary | None,
    force: bool,
    preparation,
) -> KillSummary:
    return _resolve_shutdown_summary_impl(
        context,
        remote_summary=remote_summary,
        force=force,
        shutdown_daemon_fn=shutdown_daemon,
        await_remote_shutdown_fn=lambda current, *, force: _await_remote_shutdown(
            current,
            force=force,
            expected_pids=getattr(preparation, 'control_plane_pids', ()),
        ),
        service_error_cls=CcbdServiceError,
        kill_summary_cls=KillSummary,
    )


def _finalize_kill(
    context: CliContext,
    *,
    force: bool,
    preparation,
    remote_summary: KillSummary | None,
    summary: KillSummary,
) -> KillSummary:
    return _finalize_kill_impl(
        context,
        force=force,
        preparation=preparation,
        remote_summary=remote_summary,
        summary=summary,
        set_tmux_ui_active_fn=set_tmux_ui_active,
        cleanup_project_tmux_orphans_by_socket_fn=cleanup_project_tmux_orphans_by_socket,
        terminate_runtime_pids_fn=_terminate_runtime_pids,
        tmux_cleanup_history_store_cls=TmuxCleanupHistoryStore,
        tmux_cleanup_event_cls=TmuxCleanupEvent,
        merge_cleanup_summaries_fn=_merge_cleanup_summaries,
        record_kill_report_fn=_record_kill_report,
        kill_summary_cls=KillSummary,
        clock_fn=utc_now,
    )


def _await_remote_shutdown(
    context: CliContext,
    *,
    force: bool,
    timeout_s: float = 2.5,
    expected_pids: tuple[int, ...] = (),
) -> KillSummary:
    return _await_remote_shutdown_impl(
        context,
        force=force,
        inspect_daemon_fn=inspect_daemon,
        lease_health_cls=LeaseHealth,
        kill_summary_cls=KillSummary,
        timeout_s=timeout_s,
        expected_pids=expected_pids,
        lease_pid_fn=_lease_pid,
        keeper_pid_fn=_keeper_pid,
        wait_for_pid_exit_fn=_wait_for_pid_exit,
        wait_for_keeper_exit_fn=_wait_for_keeper_exit,
        is_pid_alive_fn=is_pid_alive,
        terminate_pid_tree_fn=terminate_pid_tree,
        finalize_shutdown_lifecycle_fn=_finalize_shutdown_lifecycle,
        shutdown_timeout_s=_DEF_SHUTDOWN_TIMEOUT_S,
    )


_summary_from_stop_all_payload = _summary_from_stop_all_payload_impl
_merge_cleanup_summaries = _merge_cleanup_summaries_impl
_extra_agent_dir_names = _extra_agent_dir_names_impl
_collect_agent_pid_candidates = _collect_agent_pid_candidates_impl
_collect_project_authority_pid_candidates = _collect_project_authority_pid_candidates_impl
_read_proc_path = _read_proc_path_impl
_read_proc_cmdline = _read_proc_cmdline_impl
_path_within = _path_within_impl
_remove_pid_files = _remove_pid_files_impl


def _terminate_runtime_pids(*, project_root, pid_candidates) -> None:
    _terminate_runtime_pids_impl(
        project_root=project_root,
        pid_candidates=pid_candidates,
        is_pid_alive_fn=is_pid_alive,
        pid_matches_project_fn=_pid_matches_project,
        terminate_pid_tree_fn=terminate_pid_tree,
        remove_pid_files_fn=_remove_pid_files,
        collect_project_process_candidates_fn=_collect_project_process_candidates_impl,
    )


def _record_kill_report(
    context: CliContext,
    *,
    trigger: str,
    forced: bool,
    cleanup_summaries: tuple[ProjectTmuxCleanupSummary, ...],
) -> None:
    _record_kill_report_impl(
        context,
        trigger=trigger,
        forced=forced,
        cleanup_summaries=cleanup_summaries,
        extra_agent_dir_names_fn=_extra_agent_dir_names,
    )


def _pid_matches_project(pid: int, *, project_root, hint_paths) -> bool:
    return _pid_matches_project_impl(
        pid,
        project_root=project_root,
        hint_paths=hint_paths,
        read_proc_path_fn=_read_proc_path,
        read_proc_cmdline_fn=_read_proc_cmdline,
        path_within_fn=_path_within,
    )
