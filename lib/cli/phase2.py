from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Sequence, TextIO

from agents.config_loader import ensure_bootstrap_project_config
from cli.context import CliContextBuilder
from cli.phase2_errors import handle_phase2_exception, parse_phase2_command
from cli.phase2_runtime import (
    build_context as _build_context_impl,
    confirm_project_reset as _confirm_project_reset_impl,
    dispatch as _dispatch_impl,
    looks_like_config_validate as _looks_like_config_validate_impl,
    resolve_requested_project_root as _resolve_requested_project_root_impl,
    stream_is_tty as _stream_is_tty_impl,
)
from cli.phase2_services import build_phase2_dispatch_services
from cli.render import (
    render_cleanup_preview,
    render_cleanup_selection_execute,
    render_cleanup_selection_review,
    render_doctor_resources,
    render_doctor_storage_allocated,
    render_kill,
    write_lines,
)
from cli.services.ack import ack_reply
from cli.services.ask import exit_code_for_ask_status, submit_ask, watch_ask_job, write_ask_output
from cli.services.cancel import cancel_job
from cli.services.followup import active_job_followup
from cli.services.clear import clear_agent_context
from cli.services.compact import compact_agent_context
from cli.services.cleanup import cleanup_project_storage
from cli.services.config_ui import open_config_ui_url, prepare_config_ui
from cli.services.config_validate import effective_config_context, migrate_config_context, validate_config_context
from cli.services.project_command_approval import approve_project_commands_context, inspect_project_commands
from cli.services.doctor import doctor_summary
from cli.services.doctor_resources import (
    doctor_resources,
    sanitize_doctor_resources_error,
)
from cli.services.doctor_storage import (
    doctor_storage_allocated,
    doctor_storage_summary,
    sanitize_doctor_storage_error,
)
from cli.services.diagnostics import export_diagnostic_bundle
from cli.services.fault import arm_fault_rule, clear_fault_rule, list_fault_rules
from cli.services.frontdesk_intake_command import frontdesk_intake_command
from cli.services.inbox import inbox_target
from cli.services.daemon import KillSummary
from cli.services.kill import kill_project
from cli.services.logs import agent_logs
from cli.services.screen import agent_screen
from cli.services.loop_capacity import loop_capacity
from cli.services.loop_run_once import loop_run_once
from cli.services.loop_runner import loop_runner_auto, loop_runner_once
from cli.services.loop_topology import loop_topology
from cli.services.maintenance import maintenance_status
from cli.services.mobile import mobile_devices_status, prepare_mobile_gateway, revoke_mobile_device
from cli.services.plan_tasks import plan_task
from cli.services.questions import question_command
from cli.services.pend import pend_target
from cli.services.ping import ping_target
from cli.services.ps import ps_summary
from cli.services.queue import queue_target
from cli.services.relay_operator import relay_operator_command
from cli.services.reload import reload_config
from cli.services.restart import restart_agent
from cli.services.reset_project import reset_project_state
from cli.services.resubmit import resubmit_message
from cli.services.retry import retry_attempt
from cli.services.start import start_agents
from cli.services.trace import trace_target
from cli.services.wait import wait_for_replies
from cli.services.watch import watch_target
from project.discovery import ProjectDiscoveryError
from project.ids import compute_project_id
from storage.paths import PathLayout


def maybe_handle_phase2(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    config_command = _looks_like_config_validate(argv)
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    command = parse_phase2_command(argv, config_command=config_command, err=err)
    if command is None:
        return 2
    if _is_doctor_storage_allocated(command):
        return _handle_doctor_storage_allocated(command, cwd=cwd, out=out, err=err)
    if _is_doctor_resources(command):
        return _handle_doctor_resources(command, cwd=cwd, out=out, err=err)
    if command.kind == 'cleanup' and (command.selected_categories or command.confirm_digest is not None):
        return _handle_cleanup_selection(command, cwd=cwd, out=out, err=err)
    if command.kind == 'cleanup' and command.dry_run:
        return _handle_cleanup_preview(command, cwd=cwd, out=out, err=err)

    try:
        try:
            context = _build_context(command, cwd=cwd, out=out)
        except ProjectDiscoveryError:
            if command.kind == 'kill':
                return _render_kill_without_anchor(command, cwd=cwd, out=out)
            raise
        if _command_requires_bootstrap_config(command):
            ensure_bootstrap_project_config(context.project.project_root)
        return _dispatch(context, command, out)
    except Exception as exc:
        return handle_phase2_exception(err, command_kind=command.kind, exc=exc)


def _command_requires_bootstrap_config(command) -> bool:
    if _is_doctor_storage_allocated(command) or _is_doctor_resources(command):
        return False
    kind = getattr(command, 'kind', None)
    return kind not in {
        'cleanup',
        'config-ui',
        'config-validate',
        'kill',
        'loop-capacity',
        'loop-run-once',
        'loop-runner',
        'loop-topology',
        'plan-task',
        'question',
        'reload',
    }


def _handle_cleanup_preview(command, *, cwd: Path | None, out: TextIO, err: TextIO) -> int:
    from resource_usage.cleanup_preview import preview_cleanup
    from resource_usage.discovery import resolve_project

    try:
        payload = preview_cleanup(resolve_project(cwd or Path.cwd(), project=command.project))
    except (ValueError, RuntimeError, OSError) as exc:
        reason = 'invalid or unavailable project' if isinstance(exc, ValueError) else 'cleanup preview failed'
        print(f'command_status: failed\nerror: {reason}', file=err)
        return 1
    if command.json_output:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), file=out)
    else:
        write_lines(out, render_cleanup_preview(payload))
    return 0


_SELECTION_ERROR_CODES = frozenset({
    'invalid_selection',
    'blocked',
    'stale',
    'busy',
    'unsupported',
    'partial',
    'error',
})


def _safe_selection_error_code(exc: Exception) -> str:
    code = str(exc).strip()
    return code if code in _SELECTION_ERROR_CODES else 'error'


def _handle_cleanup_selection(command, *, cwd: Path | None, out: TextIO, err: TextIO) -> int:
    from resource_usage.cleanup_selection import SelectionError, execute_selection, review_selection
    from resource_usage.discovery import resolve_project

    is_execute = command.confirm_digest is not None
    try:
        project = resolve_project(cwd or Path.cwd(), project=command.project)
        categories = list(command.selected_categories)
        if is_execute:
            payload = execute_selection(project, categories, command.confirm_digest)
        else:
            payload = review_selection(project, categories)
    except ValueError:
        print('command_status: failed\nerror: invalid or unavailable project', file=err)
        return 1
    except SelectionError as exc:
        reason = _safe_selection_error_code(exc)
        lines = [
            'command_status: failed',
            f'error: {reason}',
        ]
        if reason == 'partial':
            lines.append('note: deletion may be partially complete; do not auto-retry; re-run with --dry-run to review')
        else:
            lines.append('note: no automatic retry; re-run with --dry-run to review')
        print('\n'.join(lines), file=err)
        return 1
    except (RuntimeError, OSError):
        action = 'cleanup execution failed' if is_execute else 'cleanup review failed'
        print(f'command_status: failed\nerror: {action}\nnote: no automatic retry', file=err)
        return 1

    if command.json_output:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), file=out)
    elif is_execute:
        write_lines(out, render_cleanup_selection_execute(payload))
    else:
        write_lines(out, render_cleanup_selection_review(payload))
    return 0


def _explicit_scope(command, cwd):
    from resource_usage.scope import resolve_projects

    paths = command.projects or ((command.project,) if command.project else ())
    return resolve_projects(cwd or Path.cwd(), paths)


def _is_doctor_storage_allocated(command) -> bool:
    return (
        getattr(command, 'kind', None) == 'doctor'
        and bool(getattr(command, 'storage', False))
        and bool(getattr(command, 'allocated', False))
    )


def _handle_doctor_storage_allocated(
    command,
    *,
    cwd: Path | None,
    out: TextIO,
    err: TextIO,
) -> int:
    try:
        if command.projects or command.include_global:
            from resource_usage.disk import scan_allocated_many

            payload = scan_allocated_many(_explicit_scope(command, cwd), include_global=command.include_global)
        else:
            payload = doctor_storage_allocated(cwd=cwd, project=command.project)
    except (ValueError, RuntimeError, OSError) as exc:
        print(
            f'command_status: failed\nerror: {sanitize_doctor_storage_error(exc)}',
            file=err,
        )
        return 1
    if bool(getattr(command, 'json_output', False)):
        out.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        out.write('\n')
        return 0
    write_lines(out, render_doctor_storage_allocated(payload))
    return 0


def _is_doctor_resources(command) -> bool:
    return (
        getattr(command, 'kind', None) == 'doctor'
        and bool(getattr(command, 'resources', False))
    )


def _handle_doctor_resources(
    command,
    *,
    cwd: Path | None,
    out: TextIO,
    err: TextIO,
) -> int:
    try:
        if command.projects:
            from resource_usage.memory import scan_memory_many

            payload = scan_memory_many(_explicit_scope(command, cwd))
        else:
            payload = doctor_resources(cwd=cwd, project=command.project)
    except (ValueError, RuntimeError, OSError) as exc:
        print(
            f'command_status: failed\nerror: {sanitize_doctor_resources_error(exc)}',
            file=err,
        )
        return 1
    if bool(getattr(command, 'json_output', False)):
        out.write(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        out.write('\n')
        return 0
    write_lines(out, render_doctor_resources(payload))
    return 0


def _render_kill_without_anchor(command, *, cwd: Path | None, out: TextIO) -> int:
    current = Path(cwd or Path.cwd()).expanduser()
    try:
        current = current.resolve()
    except Exception:
        current = current.absolute()
    project_root = _resolve_requested_project_root_impl(
        command,
        cwd=current,
        project_discovery_error_cls=ProjectDiscoveryError,
    )
    summary = KillSummary(
        project_id=compute_project_id(project_root),
        state='unmounted',
        socket_path=str(PathLayout(project_root).ccbd_socket_path),
        forced=bool(getattr(command, 'force', False)),
    )
    write_lines(out, render_kill(summary))
    return 0


def _build_context(command, *, cwd: Path | None, out: TextIO):
    return _build_context_impl(
        command,
        cwd=cwd,
        out=out,
        builder_cls=CliContextBuilder,
        reset_project_state_fn=reset_project_state,
        project_discovery_error_cls=ProjectDiscoveryError,
        confirm_project_reset_fn=_confirm_project_reset,
    )


def _confirm_project_reset(project_root: Path, *, out: TextIO) -> None:
    _confirm_project_reset_impl(
        project_root,
        out=out,
        stdin=sys.stdin,
        stream_is_tty_fn=_stream_is_tty,
    )


def _dispatch(context, command, out: TextIO) -> int:
    return _dispatch_impl(context, command, out, _dispatch_services())


def _dispatch_services():
    return build_phase2_dispatch_services(
        ack_reply=ack_reply,
        approve_project_commands_context=approve_project_commands_context,
        agent_logs=agent_logs,
        agent_screen=agent_screen,
        arm_fault_rule=arm_fault_rule,
        cancel_job=cancel_job,
        active_job_followup=active_job_followup,
        clear_agent_context=clear_agent_context,
        compact_agent_context=compact_agent_context,
        cleanup_project_storage=cleanup_project_storage,
        open_config_ui_url=open_config_ui_url,
        clear_fault_rule=clear_fault_rule,
        doctor_summary=doctor_summary,
        doctor_resources=doctor_resources,
        doctor_storage_summary=doctor_storage_summary,
        doctor_storage_allocated=doctor_storage_allocated,
        effective_config_context=effective_config_context,
        exit_code_for_ask_status=exit_code_for_ask_status,
        export_diagnostic_bundle=export_diagnostic_bundle,
        frontdesk_intake_command=frontdesk_intake_command,
        inbox_target=inbox_target,
        inspect_project_commands=inspect_project_commands,
        kill_project=kill_project,
        list_fault_rules=list_fault_rules,
        loop_capacity=loop_capacity,
        loop_run_once=loop_run_once,
        loop_runner_auto=loop_runner_auto,
        loop_runner_once=loop_runner_once,
        loop_topology=loop_topology,
        maintenance_status=maintenance_status,
        migrate_config_context=migrate_config_context,
        mobile_devices_status=mobile_devices_status,
        prepare_mobile_gateway=prepare_mobile_gateway,
        pend_target=pend_target,
        ping_target=ping_target,
        plan_task=plan_task,
        prepare_config_ui=prepare_config_ui,
        ps_summary=ps_summary,
        question_command=question_command,
        queue_target=queue_target,
        relay_operator_command=relay_operator_command,
        reload_config=reload_config,
        restart_agent=restart_agent,
        revoke_mobile_device=revoke_mobile_device,
        resubmit_message=resubmit_message,
        retry_attempt=retry_attempt,
        start_agents=start_agents,
        submit_ask=submit_ask,
        trace_target=trace_target,
        validate_config_context=validate_config_context,
        wait_for_replies=wait_for_replies,
        watch_ask_job=watch_ask_job,
        watch_target=watch_target,
        write_ask_output=write_ask_output,
    )


def _looks_like_config_validate(argv: Sequence[str]) -> bool:
    return _looks_like_config_validate_impl(argv)

def _stream_is_tty(stream: object) -> bool:
    return _stream_is_tty_impl(stream)
