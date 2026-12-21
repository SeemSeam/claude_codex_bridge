from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re

from .ops_views_common import binding_line, herdr_surface_lines


def render_doctor(payload: Mapping[str, object]) -> tuple[str, ...]:
    installation = payload.get('installation') or {}
    entrypoint = payload.get('entrypoint') or {}
    runtime = payload.get('runtime') or {}
    requirements = payload.get('requirements') or {}
    ccbd = payload['ccbd']
    lines = [
        f'project: {payload["project"]}',
        f'project_id: {payload["project_id"]}',
        f'install_path: {installation.get("path")}',
        f'install_mode: {installation.get("install_mode")}',
        f'install_source_kind: {installation.get("source_kind")}',
        f'install_version: {installation.get("version")}',
        f'install_channel: {installation.get("channel")}',
        f'install_build_time: {installation.get("build_time")}',
        f'install_platform: {installation.get("platform")}',
        f'install_arch: {installation.get("arch")}',
        f'entrypoint_status: {entrypoint.get("status")}',
        f'entrypoint_reason: {entrypoint.get("reason")}',
        f'entrypoint_path: {entrypoint.get("path")}',
        f'entrypoint_realpath: {entrypoint.get("realpath")}',
        f'entrypoint_expected_install_path: {entrypoint.get("expected_install_path")}',
        f'entrypoint_matches_current_install: {entrypoint.get("matches_current_install")}',
        f'user_id: {runtime.get("user_id")}',
        f'user_name: {runtime.get("user_name")}',
        f'home: {runtime.get("home")}',
        f'root_runtime: {runtime.get("root_runtime")}',
        f'install_root_owned: {runtime.get("install_root_owned")}',
        f'install_user_id: {runtime.get("install_user_id")}',
        f'install_user_name: {runtime.get("install_user_name")}',
        f'sudo_user: {runtime.get("sudo_user")}',
        f'project_owner: {runtime.get("project_owner")}',
        f'ccb_dir_owner: {runtime.get("ccb_dir_owner")}',
        f'install_owner: {runtime.get("install_owner")}',
        f'requirement_python_executable: {requirements.get("python_executable")}',
        f'requirement_python_version: {requirements.get("python_version")}',
        f'requirement_tmux_available: {requirements.get("tmux_available")}',
        f'requirement_tmux_path: {requirements.get("tmux_path")}',
    ]
    lines.extend(_windows_x64_release_surface_lines(payload.get('windows_x64_release_surface')))
    lines.extend([
        f'ccbd_state: {ccbd["state"]}',
        f'ccbd_pid: {ccbd.get("pid")}',
        f'ccbd_keeper_pid: {ccbd.get("keeper_pid")}',
        f'ccbd_implementation_root: {ccbd.get("implementation_root")}',
        f'ccbd_implementation_status: {ccbd.get("implementation_status")}',
        f'ccbd_implementation_reason: {ccbd.get("implementation_reason")}',
        f'ccbd_implementation_cmdline: {ccbd.get("implementation_cmdline")}',
        f'ccbd_socket_path: {ccbd.get("socket_path")}',
        f'ccbd_project_anchor_path: {ccbd.get("project_anchor_path")}',
        f'ccbd_runtime_state_root: {ccbd.get("runtime_state_root")}',
        f'ccbd_runtime_root_kind: {ccbd.get("runtime_root_kind")}',
        f'ccbd_runtime_relocation_reason: {ccbd.get("runtime_relocation_reason")}',
        f'ccbd_runtime_filesystem_hint: {ccbd.get("runtime_filesystem_hint")}',
        f'ccbd_runtime_marker_status: {ccbd.get("runtime_marker_status")}',
        f'ccbd_preferred_socket_path: {ccbd.get("preferred_socket_path")}',
        f'ccbd_effective_socket_path: {ccbd.get("effective_socket_path")}',
        f'ccbd_preferred_socket_path_bytes: {ccbd.get("preferred_socket_path_bytes")}',
        f'ccbd_effective_socket_path_bytes: {ccbd.get("effective_socket_path_bytes")}',
        f'ccbd_socket_root_kind: {ccbd.get("socket_root_kind")}',
        f'ccbd_socket_fallback_reason: {ccbd.get("socket_fallback_reason")}',
        f'ccbd_socket_filesystem_hint: {ccbd.get("socket_filesystem_hint")}',
        f'ccbd_tmux_socket_path: {ccbd.get("tmux_socket_path")}',
        f'ccbd_tmux_preferred_socket_path: {ccbd.get("tmux_preferred_socket_path")}',
        f'ccbd_tmux_effective_socket_path: {ccbd.get("tmux_effective_socket_path")}',
        f'ccbd_tmux_preferred_socket_path_bytes: {ccbd.get("tmux_preferred_socket_path_bytes")}',
        f'ccbd_tmux_effective_socket_path_bytes: {ccbd.get("tmux_effective_socket_path_bytes")}',
        f'ccbd_tmux_start_server_command: {ccbd.get("tmux_start_server_command")}',
        f'ccbd_tmux_socket_root_kind: {ccbd.get("tmux_socket_root_kind")}',
        f'ccbd_tmux_socket_fallback_reason: {ccbd.get("tmux_socket_fallback_reason")}',
        f'ccbd_tmux_socket_filesystem_hint: {ccbd.get("tmux_socket_filesystem_hint")}',
        f'ccbd_health: {ccbd["health"]}',
        f'ccbd_generation: {ccbd["generation"]}',
        f'ccbd_last_heartbeat_at: {ccbd["last_heartbeat_at"]}',
        f'ccbd_pid_alive: {ccbd["pid_alive"]}',
        f'ccbd_socket_connectable: {ccbd["socket_connectable"]}',
        f'ccbd_heartbeat_fresh: {ccbd["heartbeat_fresh"]}',
        f'ccbd_takeover_allowed: {ccbd["takeover_allowed"]}',
        f'ccbd_reason: {ccbd["reason"]}',
        f'ccbd_last_request_queue_wait_s: {ccbd.get("last_request_queue_wait_s")}',
        f'ccbd_last_submit_duration_s: {ccbd.get("last_submit_duration_s")}',
        f'ccbd_last_ping_duration_s: {ccbd.get("last_ping_duration_s")}',
        f'ccbd_last_handler_latency_s_by_op: {_format_mapping(ccbd.get("last_handler_latency_s_by_op"))}',
        f'ccbd_last_maintenance_duration_s: {ccbd.get("last_maintenance_duration_s")}',
        f'ccbd_last_heartbeat_duration_s: {ccbd.get("last_heartbeat_duration_s")}',
        f'ccbd_heartbeat_step_duration_s: {_format_mapping(ccbd.get("heartbeat_step_duration_s"))}',
        f'ccbd_last_heartbeat_agents_inspected: {ccbd.get("last_heartbeat_agents_inspected")}',
        f'ccbd_last_heartbeat_runtime_store_writes: {ccbd.get("last_heartbeat_runtime_store_writes")}',
        f'ccbd_pending_maintenance_ticks: {ccbd.get("pending_maintenance_ticks")}',
        f'ccbd_last_project_view_response_duration_s: {ccbd.get("last_project_view_response_duration_s")}',
        f'ccbd_last_project_view_build_duration_s: {ccbd.get("last_project_view_build_duration_s")}',
        f'ccbd_project_view_cache_hits: {ccbd.get("project_view_cache_hits")}',
        f'ccbd_project_view_cache_misses: {ccbd.get("project_view_cache_misses")}',
        f'ccbd_last_project_view_tmux_command_count: {ccbd.get("last_project_view_tmux_command_count")}',
        f'ccbd_last_project_view_capture_pane_count: {ccbd.get("last_project_view_capture_pane_count")}',
        f'ccbd_last_project_view_store_scan_count: {ccbd.get("last_project_view_store_scan_count")}',
        f'ccbd_rss_bytes: {ccbd.get("rss_bytes")}',
        f'ccbd_virtual_memory_bytes: {ccbd.get("virtual_memory_bytes")}',
        f'ccbd_fd_count: {ccbd.get("fd_count")}',
        f'ccbd_thread_count: {ccbd.get("thread_count")}',
        f'ccbd_service_graph_version: {ccbd.get("service_graph_version")}',
        f'ccbd_service_graph_created_at: {ccbd.get("service_graph_created_at")}',
        f'ccbd_service_graph_retained_count: {ccbd.get("service_graph_retained_count")}',
        f'ccbd_service_graph_retained_count_scope: {ccbd.get("service_graph_retained_count_scope")}',
        f'ccbd_last_reload_duration_s: {ccbd.get("last_reload_duration_s")}',
        f'ccbd_last_reload_plan_class: {ccbd.get("last_reload_plan_class")}',
        f'ccbd_last_reload_error: {ccbd.get("last_reload_error")}',
        f'ccbd_active_execution_count: {ccbd["active_execution_count"]}',
        f'ccbd_recoverable_execution_count: {ccbd["recoverable_execution_count"]}',
        f'ccbd_nonrecoverable_execution_count: {ccbd["nonrecoverable_execution_count"]}',
        f'ccbd_pending_items_count: {ccbd["pending_items_count"]}',
        f'ccbd_terminal_pending_count: {ccbd["terminal_pending_count"]}',
        f'ccbd_recoverable_execution_providers: {ccbd["recoverable_execution_providers"]}',
        f'ccbd_nonrecoverable_execution_providers: {ccbd["nonrecoverable_execution_providers"]}',
        f'ccbd_last_restore_at: {ccbd.get("last_restore_at")}',
        f'ccbd_last_restore_running_job_count: {ccbd.get("last_restore_running_job_count")}',
        f'ccbd_last_restore_restored_execution_count: {ccbd.get("last_restore_restored_execution_count")}',
        f'ccbd_last_restore_replay_pending_count: {ccbd.get("last_restore_replay_pending_count")}',
        f'ccbd_last_restore_terminal_pending_count: {ccbd.get("last_restore_terminal_pending_count")}',
        f'ccbd_last_restore_abandoned_execution_count: {ccbd.get("last_restore_abandoned_execution_count")}',
        f'ccbd_last_restore_already_active_count: {ccbd.get("last_restore_already_active_count")}',
        f'ccbd_last_restore_results_text: {ccbd.get("last_restore_results_text")}',
        f'ccbd_startup_last_at: {ccbd.get("startup_last_at")}',
        f'ccbd_startup_last_trigger: {ccbd.get("startup_last_trigger")}',
        f'ccbd_startup_last_status: {ccbd.get("startup_last_status")}',
        f'ccbd_startup_last_generation: {ccbd.get("startup_last_generation")}',
        f'ccbd_startup_last_daemon_started: {ccbd.get("startup_last_daemon_started")}',
        f'ccbd_startup_last_run_id: {ccbd.get("startup_last_run_id")}',
        f'ccbd_startup_last_requested_agents: {ccbd.get("startup_last_requested_agents")}',
        f'ccbd_startup_last_desired_agents: {ccbd.get("startup_last_desired_agents")}',
        f'ccbd_startup_last_actions: {ccbd.get("startup_last_actions")}',
        f'ccbd_startup_last_cleanup_killed: {ccbd.get("startup_last_cleanup_killed")}',
        f'ccbd_startup_last_failure_reason: {ccbd.get("startup_last_failure_reason")}',
        f'ccbd_startup_last_timings_ms: {ccbd.get("startup_last_timings_ms")}',
        f'ccbd_startup_last_operation_counts: {ccbd.get("startup_last_operation_counts")}',
        f'ccbd_startup_last_provider_prepare_count: {ccbd.get("startup_last_provider_prepare_count")}',
        f'ccbd_startup_last_agent_timings_ms: {ccbd.get("startup_last_agent_timings_ms")}',
        f'ccbd_startup_last_agent_results_text: {ccbd.get("startup_last_agent_results_text")}',
        f'ccbd_shutdown_last_at: {ccbd.get("shutdown_last_at")}',
        f'ccbd_shutdown_last_trigger: {ccbd.get("shutdown_last_trigger")}',
        f'ccbd_shutdown_last_status: {ccbd.get("shutdown_last_status")}',
        f'ccbd_shutdown_last_forced: {ccbd.get("shutdown_last_forced")}',
        f'ccbd_shutdown_last_generation: {ccbd.get("shutdown_last_generation")}',
        f'ccbd_shutdown_last_reason: {ccbd.get("shutdown_last_reason")}',
        f'ccbd_shutdown_last_stopped_agents: {ccbd.get("shutdown_last_stopped_agents")}',
        f'ccbd_shutdown_last_actions: {ccbd.get("shutdown_last_actions")}',
        f'ccbd_shutdown_last_cleanup_killed: {ccbd.get("shutdown_last_cleanup_killed")}',
        f'ccbd_shutdown_last_failure_reason: {ccbd.get("shutdown_last_failure_reason")}',
        f'ccbd_shutdown_last_runtime_states_text: {ccbd.get("shutdown_last_runtime_states_text")}',
        f'ccbd_namespace_epoch: {ccbd.get("namespace_epoch")}',
        f'ccbd_namespace_tmux_socket_path: {ccbd.get("namespace_tmux_socket_path")}',
        f'ccbd_namespace_tmux_session_name: {ccbd.get("namespace_tmux_session_name")}',
        f'ccbd_namespace_layout_version: {ccbd.get("namespace_layout_version")}',
        f'ccbd_namespace_ui_attachable: {ccbd.get("namespace_ui_attachable")}',
        f'ccbd_namespace_last_started_at: {ccbd.get("namespace_last_started_at")}',
        f'ccbd_namespace_last_destroyed_at: {ccbd.get("namespace_last_destroyed_at")}',
        f'ccbd_namespace_last_destroy_reason: {ccbd.get("namespace_last_destroy_reason")}',
        f'ccbd_namespace_last_event_kind: {ccbd.get("namespace_last_event_kind")}',
        f'ccbd_namespace_last_event_at: {ccbd.get("namespace_last_event_at")}',
        f'ccbd_namespace_last_event_epoch: {ccbd.get("namespace_last_event_epoch")}',
        f'ccbd_namespace_last_event_socket_path: {ccbd.get("namespace_last_event_socket_path")}',
        f'ccbd_namespace_last_event_session_name: {ccbd.get("namespace_last_event_session_name")}',
        f'ccbd_start_policy_auto_permission: {ccbd.get("start_policy_auto_permission")}',
        f'ccbd_start_policy_recovery_restore: {ccbd.get("start_policy_recovery_restore")}',
        f'ccbd_start_policy_last_started_at: {ccbd.get("start_policy_last_started_at")}',
        f'ccbd_start_policy_source: {ccbd.get("start_policy_source")}',
        f'ccbd_tmux_cleanup_last_kind: {ccbd.get("tmux_cleanup_last_kind")}',
        f'ccbd_tmux_cleanup_last_at: {ccbd.get("tmux_cleanup_last_at")}',
        f'ccbd_tmux_cleanup_socket_count: {ccbd.get("tmux_cleanup_socket_count")}',
        f'ccbd_tmux_cleanup_total_owned: {ccbd.get("tmux_cleanup_total_owned")}',
        f'ccbd_tmux_cleanup_total_active: {ccbd.get("tmux_cleanup_total_active")}',
        f'ccbd_tmux_cleanup_total_orphaned: {ccbd.get("tmux_cleanup_total_orphaned")}',
        f'ccbd_tmux_cleanup_total_killed: {ccbd.get("tmux_cleanup_total_killed")}',
        f'ccbd_tmux_cleanup_sockets: {ccbd.get("tmux_cleanup_sockets")}',
    ])
    for provider in requirements.get('provider_commands') or ():
        line = (
            'requirement_provider: '
            f'name={provider.get("provider")} '
            f'executable={provider.get("executable")} '
            f'available={provider.get("available")} '
            f'path={provider.get("path")}'
        )
        if provider.get('status') is not None:
            line = f'{line} status={provider.get("status")}'
        if provider.get('reason') is not None:
            line = f'{line} reason={provider.get("reason")}'
        if provider.get('warning') is not None:
            line = f'{line} warning={provider.get("warning")}'
        lines.append(line)
    for warning in runtime.get('warnings') or ():
        lines.append(f'runtime_warning: {warning}')
    for error in ccbd.get('diagnostic_errors') or ():
        lines.append(f'ccbd_diagnostic_error: {error}')
    lines.extend(herdr_surface_lines(ccbd.get('herdr_surface_projection'), prefix='ccbd_herdr'))
    diagnostics = payload.get('active_inbound_diagnostics') or ()
    lines.append(f'active_inbound_diagnostic_count: {len(diagnostics)}')
    for diagnostic in diagnostics:
        if not isinstance(diagnostic, Mapping):
            continue
        lines.append(
            'active_inbound_diagnostic: '
            f'condition={diagnostic.get("condition_kind")} '
            f'reason={diagnostic.get("reason")} '
            f'job={diagnostic.get("job_id")} '
            f'inbound={diagnostic.get("inbound_event_id")} '
            f'lease={diagnostic.get("lease_state")} '
            f'observed_for_s={diagnostic.get("observed_for_s")} '
            f'required_s={diagnostic.get("required_observation_s")} '
            f'recommended_action={diagnostic.get("recommended_action")} '
            f'automatic_action={diagnostic.get("automatic_action")}'
        )
    for agent in payload['agents']:
        lines.append(
            f'agent: name={agent["agent_name"]} health={agent["health"]} provider={agent["provider"]} completion={agent["completion_family"]}'
        )
        lines.append(binding_line(agent))
        lines.append(
            f'restore: supported={agent["execution_resume_supported"]} mode={agent["execution_restore_mode"]} reason={agent["execution_restore_reason"]}'
        )
        lines.append(f'restore_detail: {agent["execution_restore_detail"]}')
        lines.append(
            'mailbox_summary: '
            f'version={agent.get("mailbox_summary_version")} '
            f'source={agent.get("mailbox_summary_source")} '
            f'refreshed_at={agent.get("mailbox_summary_refreshed_at")} '
            f'state={agent.get("mailbox_state")} '
            f'queue={agent.get("mailbox_queue_depth")} '
            f'pending_reply={agent.get("mailbox_pending_reply_count")} '
            f'active={agent.get("mailbox_active_inbound_event_id")} '
            f'head={agent.get("mailbox_head_inbound_event_id")} '
            f'head_type={agent.get("mailbox_head_event_type")} '
            f'head_status={agent.get("mailbox_head_status")}'
        )
        projected = agent.get('mailbox_consistency_projected') or {}
        mismatches = agent.get('mailbox_consistency_mismatches') or ()
        lines.append(
            'mailbox_consistency: '
            f'status={agent.get("mailbox_consistency_status")} '
            f'mismatches={",".join(str(item) for item in mismatches) or "none"} '
            f'projected_state={projected.get("mailbox_state")} '
            f'projected_queue={projected.get("queue_depth")} '
            f'projected_pending_reply={projected.get("pending_reply_count")} '
            f'projected_active={projected.get("active_inbound_event_id")} '
            f'projected_head={projected.get("head_inbound_event_id")} '
            f'projected_head_type={projected.get("head_event_type")} '
            f'projected_head_status={projected.get("head_status")}'
        )
        if agent.get('mailbox_consistency_error'):
            lines.append(f'mailbox_consistency_error: {agent.get("mailbox_consistency_error")}')
        if agent.get("session_switch_state"):
            lines.append(
                'session_switch: '
                f'state={agent.get("session_switch_state")} '
                f'reason={agent.get("session_switch_reason")} '
                f'committed={agent.get("session_switch_committed")} '
                f'candidate_session={agent.get("session_switch_candidate_id")} '
                f'candidate_path={agent.get("session_switch_candidate_path")}'
            )
    return tuple(lines)


def _format_mapping(value: object) -> str:
    if not isinstance(value, Mapping):
        return ''
    return ','.join(f'{key}={value[key]}' for key in sorted(value))


def _windows_x64_release_surface_lines(value: object) -> list[str]:
    if not isinstance(value, Mapping):
        return []
    return [
        'windows_x64_release_surface: '
        f'surface_state={value.get("surface_state")} '
        f'failure_reason={value.get("failure_reason")} '
        f'release_install_entry={value.get("release_install_entry")} '
        f'source_install_allowed={value.get("source_install_allowed")} '
        f'source_install_entry={value.get("source_install_entry")} '
        f'update_entry={value.get("update_entry")} '
        f'managed_python_status={value.get("managed_python_status")} '
        f'native_helper_status={value.get("native_helper_status")}',
        'windows_x64_release_surface_detail: '
        f'implementation_admission={value.get("implementation_admission")} '
        f'baseline_version_status={value.get("baseline_version_status")} '
        f'upstream_gate_status={value.get("upstream_gate_status")} '
        f'upstream_failure_ref={value.get("upstream_failure_ref")} '
        f'upstream_detail_reason={value.get("upstream_detail_reason")} '
        f'beta_gaps={_format_list(value.get("beta_gaps"))}',
        'windows_x64_release_surface_next_action: '
        f'diagnostic={value.get("diagnostic")} '
        f'next_action={value.get("next_action")}',
    ]


def _format_list(value: object) -> str:
    if isinstance(value, (list, tuple, set)):
        return ','.join(str(item) for item in value) or 'none'
    text = str(value or '').strip()
    return text or 'none'


def render_doctor_storage(payload: Mapping[str, object]) -> tuple[str, ...]:
    user_provider_cache_bytes = payload.get('user_provider_cache_bytes')
    lines = [
        'storage_status: ok',
        f'storage_schema_version: {payload.get("schema_version")}',
        f'project: {payload.get("project")}',
        f'project_id: {payload.get("project_id")}',
        f'storage_runtime_root_kind: {payload.get("runtime_root_kind")}',
        f'storage_runtime_state_root: {payload.get("runtime_state_root")}',
        f'storage_shared_cache_root: {payload.get("shared_cache_root") or ""}',
        f'storage_shared_cache_root_usable: {payload.get("shared_cache_root_usable", False)}',
        f'storage_shared_cache_status: {payload.get("shared_cache_status")}',
        f'storage_shared_cache_reason: {payload.get("shared_cache_reason")}',
        f'storage_legacy_provider_cache_root: {payload.get("legacy_provider_cache_root") or ""}',
        f'storage_legacy_provider_cache_present: {payload.get("legacy_provider_cache_present", False)}',
        f'storage_legacy_provider_cache_bytes: {payload.get("legacy_provider_cache_bytes", 0)}',
        f'storage_user_provider_cache_root: {payload.get("user_provider_cache_root") or ""}',
        f'storage_user_provider_cache_present: {payload.get("user_provider_cache_present", False)}',
        f'storage_user_provider_cache_bytes: {user_provider_cache_bytes if user_provider_cache_bytes is not None else ""}',
        f'storage_user_provider_cache_size_status: {payload.get("user_provider_cache_size_status") or ""}',
        f'storage_total_bytes: {payload.get("total_bytes")}',
        f'storage_total_count: {payload.get("total_count")}',
    ]
    for storage_class, summary in sorted((payload.get('by_class') or {}).items()):
        lines.append(
            'storage_class: '
            f'class={storage_class} '
            f'bytes={summary.get("bytes")} '
            f'count={summary.get("count")}'
        )
    for provider, summary in sorted((payload.get('by_provider') or {}).items()):
        lines.append(
            'storage_provider: '
            f'provider={provider} '
            f'bytes={summary.get("bytes")} '
            f'count={summary.get("count")}'
        )
    for agent, summary in sorted((payload.get('by_agent') or {}).items()):
        lines.append(
            'storage_agent: '
            f'agent={agent} '
            f'bytes={summary.get("bytes")} '
            f'count={summary.get("count")}'
        )
    for entry in (payload.get('entries') or ())[:50]:
        lines.append(
            'storage_entry: '
            f'class={entry.get("storage_class")} '
            f'provider={entry.get("provider")} '
            f'agent={entry.get("agent")} '
            f'bytes={entry.get("size_bytes")} '
            f'active={entry.get("active")} '
            f'reclaimable={entry.get("reclaimable")} '
            f'reason={entry.get("reason")} '
            f'path={entry.get("relative_path")}'
        )
    return tuple(lines)


def render_doctor_storage_allocated(payload: Mapping[str, object]) -> tuple[str, ...]:
    coverage = _format_token(payload.get('coverage'), default='unknown')
    lines = [
        f'storage_report: {_format_token(payload.get("report"), default="storage_allocated")}',
        f'storage_schema_version: {_format_optional_int(payload.get("schema_version"))}',
        f'storage_scope: {_format_token(payload.get("scope"), default="project")}',
        f'storage_coverage: {coverage}',
        f'storage_observed_at: {_format_token(payload.get("observed_at"), default="")}',
        f'storage_logical_bytes: {_format_optional_int(payload.get("logical_bytes"))}',
        f'storage_allocated_bytes: {_format_optional_int(payload.get("allocated_bytes"))}',
        f'storage_directory_bytes: {_format_optional_int(payload.get("directory_bytes"))}',
        f'storage_shared_bytes: {_format_optional_int(payload.get("shared_bytes"))}',
        f'storage_file_count: {_format_optional_int(payload.get("file_count"))}',
    ]
    for reason, count in _sorted_safe_error_items(payload.get('errors_by_reason')):
        lines.append(f'storage_error: reason={reason} count={_format_optional_int(count)}')
    for view in ('project', 'global'):
        for key, summary in _sorted_bucket_items(payload.get(f'by_{view}')):
            lines.append(
                f'storage_{view}: {view}={key} '
                f'logical_bytes={_format_optional_int(summary.get("logical_bytes"))} '
                f'allocated_bytes={_format_optional_int(summary.get("allocated_bytes"))} '
                f'file_count={_format_optional_int(summary.get("file_count"))}'
            )
    for storage_class, summary in _sorted_bucket_items(payload.get('by_class')):
        lines.append(
            'storage_class: '
            f'class={storage_class} '
            f'logical_bytes={_format_optional_int(summary.get("logical_bytes"))} '
            f'allocated_bytes={_format_optional_int(summary.get("allocated_bytes"))} '
            f'file_count={_format_optional_int(summary.get("file_count"))}'
        )
    for provider, summary in _sorted_bucket_items(payload.get('by_provider')):
        lines.append(
            'storage_provider: '
            f'provider={provider} '
            f'logical_bytes={_format_optional_int(summary.get("logical_bytes"))} '
            f'allocated_bytes={_format_optional_int(summary.get("allocated_bytes"))} '
            f'file_count={_format_optional_int(summary.get("file_count"))}'
        )
    for agent, summary in _sorted_bucket_items(payload.get('by_agent')):
        lines.append(
            'storage_agent: '
            f'agent={agent} '
            f'logical_bytes={_format_optional_int(summary.get("logical_bytes"))} '
            f'allocated_bytes={_format_optional_int(summary.get("allocated_bytes"))} '
            f'file_count={_format_optional_int(summary.get("file_count"))}'
        )
    rebuildable_rows = _sorted_rebuildable_cache_rows(payload.get('rebuildable_cache'))
    if rebuildable_rows:
        lines.append('storage_rebuildable_cache_note: inventory only; not an estimate of reclaimable space')
        for row in rebuildable_rows:
            lines.append(
                'storage_rebuildable_cache: '
                f'project={row.project} '
                f'agent={row.agent} '
                f'provider={row.provider} '
                f'logical_bytes={_format_optional_int(row.logical_bytes)} '
                f'allocated_bytes={_format_optional_int(row.allocated_bytes)} '
                f'file_count={_format_optional_int(row.file_count)}'
            )
    return tuple(lines)


_RESOURCE_ROLE_ORDER = ('core', 'provider', 'helper', 'tool', 'shared', 'unattributed')
_SAFE_REASON_CODE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')
_SAFE_STORAGE_PROJECT_RE = re.compile(r'project|shared|global|project_[1-9][0-9]?')
_SAFE_AGENT_TOKEN_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
_SAFE_PROVIDER_TOKEN_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')
_PROJECT_COVERAGE_VALUES = frozenset({'complete', 'partial', 'unsupported'})
_REBUILDABLE_CACHE_KEYS = frozenset({
    'project',
    'agent',
    'provider',
    'logical_bytes',
    'allocated_bytes',
    'file_count',
})


@dataclass(frozen=True, slots=True)
class _RebuildableCacheRow:
    project: str
    agent: str
    provider: str
    logical_bytes: int | None
    allocated_bytes: int | None
    file_count: int | None


def render_doctor_resources(payload: Mapping[str, object]) -> tuple[str, ...]:
    coverage = _format_token(payload.get('coverage'), default='unknown')
    platform_name = _format_token(payload.get('platform'), default='unknown')
    observed_at = _format_token(payload.get('observed_at'), default='unknown')
    lines = [
        f'resources_report: {_format_token(payload.get("report"), default="resources")}',
        f'resources_schema_version: {_format_optional_int(payload.get("schema_version"))}',
        f'resources_scope: {_format_token(payload.get("scope"), default="project")}',
        f'resources_platform: {platform_name}',
        f'resources_coverage: {coverage}',
        f'resources_observed_at: {observed_at}',
        f'resources_process_count: {_format_optional_int(payload.get("process_count"))}',
        f'resources_pss_bytes: {_format_optional_int(payload.get("pss_bytes"))}',
        f'resources_swap_pss_bytes: {_format_optional_int(payload.get("swap_pss_bytes"))}',
        f'resources_rss_bytes: {_format_optional_int(payload.get("rss_bytes"))}',
        f'resources_footprint_bytes: {_format_optional_int(payload.get("footprint_bytes"))}',
    ]
    for reason, count in _sorted_safe_error_items(payload.get('errors_by_reason')):
        lines.append(f'resources_error: reason={reason} count={_format_optional_int(count)}')
    for label, summary in _sorted_resource_project_items(payload.get('by_project')):
        project_line = f'resources_project: project={label}'
        if label != 'shared' and 'coverage' in summary:
            project_line = f'{project_line} coverage={_format_project_coverage(summary.get("coverage"))}'
        lines.append(f'{project_line} {_format_resource_bucket(summary)}')
        if label != 'shared':
            for reason, count in _sorted_safe_error_items(summary.get('errors_by_reason')):
                lines.append(
                    f'resources_error: project={label} reason={reason} count={_format_optional_int(count)}'
                )
        for agent, bucket in _sorted_bucket_items(summary.get('by_agent')):
            lines.append(f'resources_agent: project={label} agent={agent} {_format_resource_bucket(bucket)}')
    for role, summary in _sorted_role_bucket_items(payload.get('by_role')):
        lines.append(f'resources_role: role={role} {_format_resource_bucket(summary)}')
    for agent, summary in _sorted_bucket_items(payload.get('by_agent')):
        lines.append(f'resources_agent: agent={agent} {_format_resource_bucket(summary)}')
    for provider, summary in _sorted_bucket_items(payload.get('by_provider')):
        lines.append(f'resources_provider: provider={provider} {_format_resource_bucket(summary)}')
    return tuple(lines)


def render_cleanup_preview(payload: Mapping[str, object]) -> tuple[str, ...]:
    def totals(row: Mapping[str, object]) -> str:
        return ' '.join(f'{key}={_format_optional_int(row.get(key))}' for key in (
            'candidate_count', 'logical_bytes', 'estimated_reclaimable_bytes',
        ))

    lines = [
        'cleanup_preview: read-only; no files deleted',
        f'coverage: {payload["coverage"]}',
        f'blocked: {str(payload["blocked"]).lower()}',
        f'total: {totals(payload)}',
    ]
    for name, row in _sorted_bucket_items(payload.get('by_category')):
        lines.append(f'category: {_safe_reason_code(name)} {totals(row)}')
    for key, label in (('errors_by_reason', 'error'), ('skipped_by_reason', 'skipped')):
        for reason, count in _sorted_safe_error_items(payload.get(key)):
            lines.append(f'{label}: reason={reason} count={_format_optional_int(count)}')
    return tuple(lines)


def render_cleanup_selection_review(payload: Mapping[str, object]) -> tuple[str, ...]:
    categories = [
        _safe_reason_code(item)
        for item in (payload.get('categories') or ())
        if isinstance(item, str)
    ]
    digest = _format_token(payload.get('digest'), default='unknown')
    totals = ' '.join(
        f'{key}={_format_optional_int(payload.get(key))}'
        for key in ('candidate_count', 'logical_bytes', 'estimated_reclaimable_bytes')
    )
    return (
        'cleanup_selection_review: read-only; no files deleted',
        'scope: current_project',
        f'categories: {",".join(categories) if categories else "none"}',
        f'total: {totals}',
        f'digest: {digest}',
        'warning: confirmed deletion is irreversible and will not auto-retry on failure',
        f'confirm: re-run with --select <category> and --confirm {digest}',
    )


def render_cleanup_selection_execute(payload: Mapping[str, object]) -> tuple[str, ...]:
    categories = [
        _safe_reason_code(item)
        for item in (payload.get('categories') or ())
        if isinstance(item, str)
    ]
    removed_count = _format_optional_int(payload.get('removed_count'))
    return (
        'cleanup_selection_execute: completed; deletion is irreversible',
        'scope: current_project',
        f'categories: {",".join(categories) if categories else "none"}',
        f'removed_count: {removed_count}',
        'note: no automatic retry is performed on failure',
    )


def _format_token(value: object, *, default: str) -> str:
    if not isinstance(value, str):
        return default
    text = value.strip()
    if not text or any(ch.isspace() for ch in text):
        return default
    return text


def _safe_reason_code(value: object) -> str:
    if not isinstance(value, str):
        return 'unknown_reason'
    text = value.strip()
    if _SAFE_REASON_CODE_RE.fullmatch(text):
        return text
    return 'unknown_reason'


def _format_storage_project(value: object) -> str:
    if isinstance(value, str) and _SAFE_STORAGE_PROJECT_RE.fullmatch(value):
        return value
    return 'unknown'


def _format_cache_agent(value: object) -> str:
    if isinstance(value, str) and '..' not in value and _SAFE_AGENT_TOKEN_RE.fullmatch(value):
        return value
    return 'unknown'


def _format_cache_provider(value: object) -> str:
    if isinstance(value, str) and _SAFE_PROVIDER_TOKEN_RE.fullmatch(value):
        return value
    return 'unknown'


def _format_project_coverage(value: object) -> str:
    if isinstance(value, str) and value in _PROJECT_COVERAGE_VALUES:
        return value
    return 'unknown'


def _project_sort_key(project: str) -> tuple[int, int, str]:
    if project == 'project':
        return (0, 0, project)
    if project.startswith('project_'):
        return (1, int(project[len('project_'):]), project)
    if project == 'global':
        return (2, 0, project)
    if project == 'shared':
        return (3, 0, project)
    return (4, 0, project)


def _sorted_rebuildable_cache_rows(value: object) -> list[_RebuildableCacheRow]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    rows: list[_RebuildableCacheRow] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        if not any(key in item for key in _REBUILDABLE_CACHE_KEYS):
            continue
        rows.append(
            _RebuildableCacheRow(
                project=_format_storage_project(item.get('project')),
                agent=_format_cache_agent(item.get('agent')),
                provider=_format_cache_provider(item.get('provider')),
                logical_bytes=_optional_nonneg_int(item.get('logical_bytes')),
                allocated_bytes=_optional_nonneg_int(item.get('allocated_bytes')),
                file_count=_optional_nonneg_int(item.get('file_count')),
            )
        )
    rows.sort(
        key=lambda row: (
            row.allocated_bytes is None,
            -(row.allocated_bytes or 0),
            row.logical_bytes is None,
            -(row.logical_bytes or 0),
            row.file_count is None,
            -(row.file_count or 0),
            _project_sort_key(row.project),
            row.agent == 'unknown',
            row.agent,
            row.provider == 'unknown',
            row.provider,
        )
    )
    return rows


def _sorted_resource_project_items(value: object) -> list[tuple[str, Mapping[str, object]]]:
    if not isinstance(value, Mapping):
        return []
    items = [
        (_format_storage_project(name), summary)
        for name, summary in value.items()
        if isinstance(summary, Mapping)
    ]
    items.sort(key=lambda item: _project_sort_key(item[0]))
    return items


def _sorted_safe_error_items(value: object) -> list[tuple[str, int | None]]:
    if not isinstance(value, Mapping):
        return []
    merged: dict[str, int | None] = {}
    for raw_reason, raw_count in value.items():
        reason = _safe_reason_code(raw_reason)
        count = _optional_nonneg_int(raw_count)
        if reason not in merged:
            merged[reason] = count
        elif merged[reason] is not None and count is not None:
            merged[reason] += count
        else:
            merged[reason] = None
    return sorted(merged.items(), key=lambda item: item[0])


def _sorted_role_bucket_items(value: object) -> list[tuple[str, Mapping[str, object]]]:
    if not isinstance(value, Mapping):
        return []
    rank = {name: index for index, name in enumerate(_RESOURCE_ROLE_ORDER)}
    items = [
        (str(name), summary)
        for name, summary in value.items()
        if isinstance(summary, Mapping)
    ]
    items.sort(key=lambda item: (rank.get(item[0], len(rank)), item[0]))
    return items


def _format_resource_bucket(summary: Mapping[str, object]) -> str:
    return (
        f'process_count={_format_optional_int(summary.get("process_count"))} '
        f'pss_bytes={_format_optional_int(summary.get("pss_bytes"))} '
        f'swap_pss_bytes={_format_optional_int(summary.get("swap_pss_bytes"))} '
        f'rss_bytes={_format_optional_int(summary.get("rss_bytes"))} '
        f'footprint_bytes={_format_optional_int(summary.get("footprint_bytes"))}'
    )


def _optional_nonneg_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _format_optional_int(value: object) -> str:
    parsed = _optional_nonneg_int(value)
    return str(parsed) if parsed is not None else 'unknown'


def _sorted_bucket_items(value: object) -> list[tuple[str, Mapping[str, object]]]:
    if not isinstance(value, Mapping):
        return []
    return [
        (str(name), summary)
        for name, summary in sorted(value.items(), key=lambda item: str(item[0]))
        if isinstance(summary, Mapping)
    ]


__all__ = [
    'render_cleanup_preview',
    'render_cleanup_selection_execute',
    'render_cleanup_selection_review',
    'render_doctor',
    'render_doctor_resources',
    'render_doctor_storage',
    'render_doctor_storage_allocated',
]
