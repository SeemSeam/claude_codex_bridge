from __future__ import annotations

import math
import sys
from time import monotonic_ns, time

from ccbd import worker_lifecycle
from ccbd.interactive_hibernation import retained as retains_native_pane
from ccbd.models import CcbdStartupAgentResult
from terminal_runtime.tmux_identity import pane_visual

from .agent_runtime_binding import resolve_runtime_binding_state
from .agent_runtime_models import StartAgentExecution


_AGENT_TIMING_FIELDS = (
    'prepare_launch_context',
    'build_start_cmd',
    'tmux_respawn',
    'pane_identity',
    'pane_agent_report',
    'session_write',
    'provider_post_launch',
    'binding_resolve',
    'pane_and_runtime_facts',
    'authority_commit',
    'restore_bookkeeping',
)


_TMUX_LAUNCH_SHELL_NAMES = frozenset({'ash', 'bash', 'dash', 'fish', 'ksh', 'sh', 'zsh'})
_TMUX_PROVIDER_PROCESS_NAMES = {
    'omp': frozenset({'omp', 'bun'}),
    'pi': frozenset({'pi', 'node', 'nodejs', 'bun'}),
}


def _worker_launch_gate(runtime_service, *, namespace_backend_impl, assigned_pane_ref,
                        placeholder_fn=None, retained_pane_proof=None, assigned_pane_id=None,
                        tmux_socket_path=None, namespace_ref=None, native_launch=None):
    """The settled-worker gate for a start-flow launch that replaces the assigned pane.

    Only a tmux-family pane can host a proven worker: herdr panes are not tmux, so no
    gate is built there and the launch behaves exactly as before. ``None`` also keeps a
    caller without layout or registry unfenced, as ``worker_lifecycle`` already allows.
    ``placeholder_fn`` is the fresh-start proof a start that created its namespace in this
    call hands over per agent; without it the gate is exactly what every other caller gets.
    """
    if str(namespace_backend_impl or '').strip().lower() == 'herdr':
        return None
    if isinstance(assigned_pane_ref, dict) and str(assigned_pane_ref.get('backend_impl') or '').strip() == 'herdr':
        return None
    layout = getattr(runtime_service, '_layout', None)
    registry = getattr(runtime_service, '_registry', None)
    if layout is None or registry is None:
        return None

    def gate(agent_name, launch):
        if retained_pane_proof is not None or native_launch is not None:
            pane = ((tmux_socket_path, assigned_pane_id, namespace_ref, retained_pane_proof)
                    if retained_pane_proof is not None else None)
            return worker_lifecycle.launch_past_worker(
                worker_lifecycle.source_for(layout, registry), agent_name, launch,
                placeholder=placeholder_fn(agent_name) if placeholder_fn is not None else None,
                retained_pane=pane, native_launch=native_launch)
        if placeholder_fn is None:
            return worker_lifecycle.launch_past_worker(
                worker_lifecycle.source_for(layout, registry), agent_name, launch)
        return worker_lifecycle.launch_past_worker(
            worker_lifecycle.source_for(layout, registry), agent_name, launch,
            placeholder=placeholder_fn(agent_name))

    return gate


def _namespace_assigned_pane_id(
    *,
    assigned_pane_id: str | None,
    stale_binding: bool,
    tmux_socket_path: str | None,
) -> str | None:
    if stale_binding:
        return None
    pane_id = str(assigned_pane_id or '').strip()
    if not pane_id or not pane_id.startswith('%'):
        return None
    if not str(tmux_socket_path or '').strip():
        return None
    return pane_id


def _binding_attr(binding, field_name: str):
    return getattr(binding, field_name, None) if binding is not None else None


def _best_effort_resolve_pane_pid(*, pane_id, namespace_backend_impl, resolver) -> int | None:
    """方向 A：herdr pane-backed agent 回填 runtime_pid。

    binding.runtime_pid 来自 provider session（herdr pane respawn 不经
    provider session，故为 None）。用注入的 resolver 从 herdr ``pane
    process-info`` 查询 pane 前台进程 pid。best-effort：任何失败返回 None。

    ``pane_id`` 优先用 binding_state.runtime_pane_id（herdr 实际 pane）；
    binding.pane_id 在 herdr 下可能为空（binding 不经 provider session）。
    """
    if resolver is None:
        return None
    if str(namespace_backend_impl or '').strip().lower() != 'herdr':
        return None
    if not pane_id:
        return None
    try:
        pid = resolver(pane_id)
    except Exception:
        return None
    if pid is None:
        return None
    try:
        return int(pid)
    except (TypeError, ValueError):
        return None


def _is_exact_tmux_pane_id(value: object) -> bool:
    text = str(value or '').strip()
    return text.startswith('%') and text.isascii() and text[1:].isdigit()


def _normalized_process_name(value: object) -> str:
    raw = str(value or '').strip()
    if not raw or raw.startswith('-'):
        return ''
    return raw.replace('\\', '/').rsplit('/', 1)[-1].lower()


def _is_launch_shell_name(value: object) -> bool:
    raw = str(value or '').strip()
    if not raw:
        return False
    name = raw.lstrip('-').replace('\\', '/').rsplit('/', 1)[-1].lower()
    return name in _TMUX_LAUNCH_SHELL_NAMES


def _process_name_matches_provider(value: object, *, provider: str) -> bool:
    return _normalized_process_name(value) in _TMUX_PROVIDER_PROCESS_NAMES[provider]


def _default_process_source():
    try:
        if sys.platform == 'linux':
            from resource_usage.linux import LinuxSource

            return LinuxSource()
        if sys.platform == 'darwin':
            from resource_usage.macos import MacOSSource

            return MacOSSource()
    except Exception:
        return None
    return None


def _verify_tmux_launch_provider_pid(
    pane_pid: int,
    *,
    provider: str,
    process_source,
    launch_started_at: float,
) -> int | None:
    """Verify the actual kernel PID matches OMP/Pi, never a shell.

    When ``sh -lc`` / login shell remains as ``pane_pid``, accept only a
    validated unique direct matching child process (verified ppid, monotonic
    start identity, and no unrelated direct sibling jobs).
    """
    if process_source is None:
        return None
    try:
        root = process_source.info(pane_pid)
        # Linux btime is rounded to whole seconds; start ticks also truncate.
        tolerance = 1.05 if process_source.platform == 'linux' else 0.0
        if root.pid != pane_pid or root.started_at < launch_started_at - tolerance:
            return None
        candidate = root
        if _is_launch_shell_name(root.name):
            children = process_source.children(pane_pid)
            if len(children) != 1 or children[0] == pane_pid:
                return None
            candidate = process_source.info(children[0])
            if candidate.pid != children[0] or candidate.ppid != pane_pid or candidate.start < root.start:
                return None
            if process_source.info(pane_pid) != root or process_source.children(pane_pid) != children:
                return None
        if not _process_name_matches_provider(candidate.name, provider=provider):
            return None
        if process_source.info(candidate.pid) != candidate:
            return None
        return candidate.pid
    except (OSError, ValueError, OverflowError):
        return None


def _best_effort_resolve_tmux_launch_pane_pid(
    *,
    binding_state,
    agent_name: str,
    provider: str,
    launch_started_at: float,
    project_id: str,
    tmux_socket_path: str | None,
    tmux_session_name: str | None,
    assigned_pane_id: str | None,
    namespace_epoch: int | None,
    workspace_window_id: str | None,
    window_name: str | None,
    resolver,
    process_source=None,
) -> int | None:
    """Resolve runtime_pid for fresh OMP/Pi tmux launches from verified kernel + pane evidence.

    Fail-closed: only accepts a kernel-verified OMP/Pi PID (either ``pane_pid``
    itself or a validated unique direct child of a launch shell) when the fresh
    launch created a live binding in the current project tmux namespace/socket
    and all pane ownership options (including per-launch ``ccb_session_id``)
    match. Never trusts ``pane_current_command`` alone, never adopts a shell or
    arbitrary job, and leaves other providers and herdr untouched.
    """
    binding = binding_state.binding
    pane_id = binding_state.project_socket_active_pane_id
    if resolver is None or binding is None or not _is_exact_tmux_pane_id(pane_id):
        return None
    # runtime_pane_facts only sets project_socket_active_pane_id on a socket match.
    if (
        not tmux_socket_path or not binding.tmux_socket_path
        or binding.provider != provider or binding.terminal != 'tmux'
        or binding.pane_state != 'alive' or binding_state.runtime_ref != f'tmux:{pane_id}'
        or binding.pane_id != pane_id or binding.active_pane_id != pane_id
        or (assigned_pane_id is not None and assigned_pane_id != pane_id)
        or not project_id or not agent_name or not binding.ccb_session_id
    ):
        return None
    try:
        record = resolver(pane_id)
    except Exception:
        return None
    if record is None or record.pane_id != pane_id or not record.matches_authoritative_topology(
        tmux_session_name=tmux_session_name, project_id=project_id, role='agent',
        slot_key=agent_name, window_name=window_name or None, namespace_epoch=namespace_epoch,
    ):
        return None
    if record.agent_label != agent_name or record.ccb_session_id != binding.ccb_session_id:
        return None
    if not window_name and workspace_window_id and record.window_id != workspace_window_id:
        return None
    pane_pid = record.pane_pid
    if type(pane_pid) is not int or pane_pid <= 0:
        return None
    if not (_process_name_matches_provider(record.pane_current_command, provider=provider)
            or _is_launch_shell_name(record.pane_current_command)):
        return None
    source = process_source if process_source is not None else _default_process_source()
    return _verify_tmux_launch_provider_pid(
        pane_pid,
        provider=provider,
        launch_started_at=launch_started_at,
        process_source=source,
    )


def _runtime_ref_prefix(
    namespace_backend_impl: str | None,
    assigned_pane_ref: dict[str, object] | None,
) -> str:
    """按后端选择 runtime_ref 前缀（design I-2）。

    tmux/rmux → ``tmux:``，herdr → ``mux:``。
    优先取 namespace_backend_impl，其次 assigned_pane_ref['backend_impl']。
    """
    backend = str(namespace_backend_impl or '').strip().lower()
    if not backend and isinstance(assigned_pane_ref, dict):
        backend = str(assigned_pane_ref.get('backend_impl') or '').strip().lower()
    if backend == 'herdr':
        return 'mux'
    return 'tmux'


def start_agent_runtime(
    *,
    context,
    command,
    runtime_service,
    agent_name: str,
    spec,
    plan,
    binding,
    raw_binding,
    stale_binding: bool,
    assigned_pane_id: str | None,
    assigned_pane_ref: dict[str, object] | None = None,
    namespace_ref: dict[str, object] | None = None,
    style_index: int,
    project_id: str,
    tmux_socket_path: str | None,
    tmux_session_name: str | None = None,
    namespace_backend_impl: str | None = None,
    namespace_epoch: int | None,
    ensure_agent_runtime_fn,
    launch_binding_hint_fn,
    relabel_project_namespace_pane_fn,
    same_tmux_socket_path_fn,
    workspace_window_id: str | None = None,
    workspace_epoch: int | None = None,
    window_name: str | None = None,
    namespace_pane_records: dict[str, object] | None = None,
    provider_prepared: bool = False,
    effective_command=None,
    provider_prepare_ms: float = 0.0,
    binding_reject_reason: str | None = None,
    pane_runtime_pid_resolver=None,
    tmux_pane_evidence_resolver=None,
    worker_gate_placeholder_fn=None,
    retained_pane_proof=None,
    process_source=None,
) -> StartAgentExecution:
    started_ns = monotonic_ns()
    launch_started_at = time()
    timings_ms: dict[str, float] = {}
    facts_started_ns = monotonic_ns()
    try:
        original_pane_id = _binding_attr(binding, 'pane_id') or _binding_attr(binding, 'active_pane_id')
        original_namespace_record = (namespace_pane_records or {}).get(str(original_pane_id or ''))
        reused_pane_identity_current = _pane_identity_is_current(
            original_namespace_record,
            binding=binding,
            agent_name=agent_name,
            project_id=project_id,
            style_index=style_index,
            window_name=window_name,
            namespace_epoch=namespace_epoch,
        )
        _record_elapsed_ms(timings_ms, 'pane_and_runtime_facts', facts_started_ns)
        binding_state = resolve_runtime_binding_state(
            context=context,
            command=command,
            agent_name=agent_name,
            spec=spec,
            plan=plan,
            binding=binding,
            raw_binding=raw_binding,
            stale_binding=stale_binding,
            assigned_pane_id=assigned_pane_id,
            assigned_pane_ref=assigned_pane_ref,
            namespace_ref=namespace_ref,
            style_index=style_index,
            project_id=project_id,
            tmux_socket_path=tmux_socket_path,
            namespace_backend_impl=namespace_backend_impl,
            namespace_epoch=namespace_epoch,
            window_name=window_name,
            ensure_agent_runtime_fn=ensure_agent_runtime_fn,
            launch_binding_hint_fn=launch_binding_hint_fn,
            relabel_project_namespace_pane_fn=relabel_project_namespace_pane_fn,
            same_tmux_socket_path_fn=same_tmux_socket_path_fn,
            provider_prepared=provider_prepared,
            effective_command=effective_command,
            reused_pane_identity_current=reused_pane_identity_current,
            reconcile_retained=retained_pane_proof is not None and retains_native_pane(
                getattr(runtime_service, '_layout', None), agent_name,
            ),
            worker_gate_fn=_worker_launch_gate(
                runtime_service,
                namespace_backend_impl=namespace_backend_impl,
                assigned_pane_ref=assigned_pane_ref,
                placeholder_fn=worker_gate_placeholder_fn,
                retained_pane_proof=retained_pane_proof,
                assigned_pane_id=assigned_pane_id,
                tmux_socket_path=tmux_socket_path,
                namespace_ref=namespace_ref,
                native_launch=((context, effective_command or command, plan)
                               if getattr(spec, 'native_residency', False) else None),
            ),
            timings_ms=timings_ms,
        )
    except Exception as exc:
        _record_failed_agent_result(
            exc,
            started_ns=started_ns,
            timings_ms=timings_ms,
            agent_name=agent_name,
            spec=spec,
            plan=plan,
            binding_reject_reason=binding_reject_reason,
            provider_prepare_ms=provider_prepare_ms,
            provider_prepared=provider_prepared,
        )
        raise
    facts_started_ns = monotonic_ns()
    try:
        registry = getattr(runtime_service, '_registry', None)
        existing = registry.get(agent_name) if registry is not None else None
        reused_existing_binding = binding is not None and binding_state.agent_action == 'attached'
        preserve_existing_success_health = bool(
            reused_existing_binding
            and existing is not None
            and getattr(existing, 'health', None) in {'healthy', 'restored'}
        )
        namespace_pane_id = _namespace_assigned_pane_id(
            assigned_pane_id=assigned_pane_id,
            stale_binding=stale_binding,
            tmux_socket_path=tmux_socket_path,
        )
        namespace_runtime_ref = (
            f'{_runtime_ref_prefix(namespace_backend_impl, assigned_pane_ref)}:{namespace_pane_id}'
            if namespace_pane_id else None
        )
        namespace_socket_path = str(tmux_socket_path or '').strip() or None
        binding_pane_id = _binding_attr(binding_state.binding, 'pane_id') or namespace_pane_id
        namespace_record = (namespace_pane_records or {}).get(str(binding_pane_id or ''))
        tmux_window_id = (
            getattr(namespace_record, 'window_id', None)
            or _binding_attr(binding_state.binding, 'tmux_window_id')
        )
        tmux_window_name = (
            window_name
            or getattr(namespace_record, 'ccb_window', None)
            or getattr(namespace_record, 'window_name', None)
            or _binding_attr(binding_state.binding, 'tmux_window_name')
        )
        backend = namespace_backend_impl or (assigned_pane_ref or {}).get('backend_impl') or 'tmux'
        fresh_tmux_launch = (
            binding_state.agent_action in {'launched', 'relaunched'}
            and spec.provider in _TMUX_PROVIDER_PROCESS_NAMES and backend == 'tmux'
        )
        attach_kwargs = dict(
            agent_name=agent_name,
            workspace_path=str(plan.workspace_path),
            backend_type=spec.runtime_mode.value,
            runtime_ref=binding_state.runtime_ref or namespace_runtime_ref,
            session_ref=binding_state.session_ref,
            health=None if preserve_existing_success_health else binding_state.health,
            provider=spec.provider,
            runtime_root=_binding_attr(binding_state.binding, 'runtime_root'),
            runtime_pid=(
                _binding_attr(binding_state.binding, 'runtime_pid')
                or _best_effort_resolve_pane_pid(
                    pane_id=(
                        binding_state.runtime_pane_id
                        or _binding_attr(binding_state.binding, 'pane_id')
                        or _binding_attr(binding_state.binding, 'active_pane_id')
                    ),
                    namespace_backend_impl=namespace_backend_impl,
                    resolver=pane_runtime_pid_resolver,
                )
            ),
            terminal_backend=(
                _binding_attr(binding_state.binding, 'terminal')
                or ('tmux' if namespace_pane_id else None)
            ),
            pane_id=_binding_attr(binding_state.binding, 'pane_id') or namespace_pane_id,
            active_pane_id=(
                _binding_attr(binding_state.binding, 'active_pane_id') or namespace_pane_id
            ),
            pane_title_marker=_binding_attr(binding_state.binding, 'pane_title_marker'),
            pane_state=_binding_attr(binding_state.binding, 'pane_state'),
            tmux_socket_name=_binding_attr(binding_state.binding, 'tmux_socket_name'),
            tmux_socket_path=_binding_attr(binding_state.binding, 'tmux_socket_path') or (
                namespace_socket_path if namespace_pane_id else None
            ),
            tmux_window_name=tmux_window_name,
            tmux_window_id=tmux_window_id,
            session_file=_binding_attr(binding_state.binding, 'session_file'),
            session_id=_binding_attr(binding_state.binding, 'session_id'),
            slot_key=agent_name,
            window_id=tmux_window_id or (workspace_window_id if window_name is None else None),
            workspace_epoch=workspace_epoch,
            lifecycle_state=binding_state.lifecycle_state,
            managed_by='ccbd',
            binding_source='provider-session',
        )
        if fresh_tmux_launch:
            # The same pane can host successive launches. Never inherit its previous PID.
            attach_kwargs['fresh_launch'] = True
            if not attach_kwargs['runtime_pid'] and not getattr(spec, 'provider_command_template', None):
                attach_kwargs['runtime_pid'] = _best_effort_resolve_tmux_launch_pane_pid(
                    binding_state=binding_state, agent_name=agent_name, provider=spec.provider,
                    launch_started_at=launch_started_at, project_id=project_id,
                    tmux_socket_path=tmux_socket_path, tmux_session_name=tmux_session_name,
                    assigned_pane_id=assigned_pane_id, namespace_epoch=namespace_epoch,
                    workspace_window_id=workspace_window_id, window_name=window_name,
                    resolver=tmux_pane_evidence_resolver, process_source=process_source,
                )
        attempt_id = str(getattr(existing, 'mount_attempt_id', '') or '').strip() or None
    except Exception as exc:
        _record_elapsed_ms(timings_ms, 'pane_and_runtime_facts', facts_started_ns)
        _record_failed_agent_result(
            exc,
            started_ns=started_ns,
            timings_ms=timings_ms,
            agent_name=agent_name,
            spec=spec,
            plan=plan,
            binding_reject_reason=binding_reject_reason,
            provider_prepare_ms=provider_prepare_ms,
            provider_prepared=provider_prepared,
        )
        raise
    _record_elapsed_ms(timings_ms, 'pane_and_runtime_facts', facts_started_ns)

    attach_started_ns = monotonic_ns()
    try:
        warm_reuse_without_store_write = (
            reused_existing_binding
            and preserve_existing_success_health
            and existing is not None
            and _existing_runtime_matches_attach(existing, attach_kwargs)
        )
        if warm_reuse_without_store_write:
            runtime = existing
        elif attempt_id and getattr(existing, 'reconcile_state', None) == 'starting':
            runtime, applied = runtime_service.attach_mount_attempt_authority(
                attempt_id=attempt_id,
                **attach_kwargs,
            )
            if not applied:
                raise RuntimeError(
                    f'startup mount attempt authority was superseded for {agent_name}'
                )
        else:
            runtime = runtime_service.attach(**attach_kwargs)
        layout = getattr(runtime_service, '_layout', None)
        registry = getattr(runtime_service, '_registry', None)
        if binding_state.agent_action == 'attached' and retains_native_pane(layout, agent_name):
            from ccbd.interactive_hibernation_restart import finalize_published_sleep

            finalize_published_sleep(worker_lifecycle.source_for(layout, registry), agent_name)
    except Exception as exc:
        _record_elapsed_ms(timings_ms, 'authority_commit', attach_started_ns)
        _record_failed_agent_result(
            exc,
            started_ns=started_ns,
            timings_ms=timings_ms,
            agent_name=agent_name,
            spec=spec,
            plan=plan,
            binding_reject_reason=binding_reject_reason,
            provider_prepare_ms=provider_prepare_ms,
            provider_prepared=provider_prepared,
        )
        raise
    _record_elapsed_ms(timings_ms, 'authority_commit', attach_started_ns)

    restore_started_ns = monotonic_ns()
    actions_taken = list(binding_state.actions_taken)
    try:
        if command.restore and binding_state.agent_action != 'degraded' and not reused_existing_binding:
            runtime_service.restore(agent_name)
            actions_taken.append(f'restore_runtime:{agent_name}')
            refreshed_runtime = registry.get(agent_name) if registry is not None else None
            if (
                refreshed_runtime is not None
                and getattr(refreshed_runtime, 'health', None) == 'restored'
                and getattr(refreshed_runtime, 'runtime_ref', None) == runtime.runtime_ref
                and getattr(refreshed_runtime, 'session_ref', None) == runtime.session_ref
            ):
                runtime = refreshed_runtime
    except Exception as exc:
        _record_elapsed_ms(timings_ms, 'restore_bookkeeping', restore_started_ns)
        _record_failed_agent_result(
            exc,
            started_ns=started_ns,
            timings_ms=timings_ms,
            agent_name=agent_name,
            spec=spec,
            plan=plan,
            binding_reject_reason=binding_reject_reason,
            provider_prepare_ms=provider_prepare_ms,
            provider_prepared=provider_prepared,
        )
        raise
    _record_elapsed_ms(timings_ms, 'restore_bookkeeping', restore_started_ns)

    try:
        result_fields = dict(
            agent_name=agent_name,
            provider=spec.provider,
            action=binding_state.agent_action,
            health=getattr(runtime, 'health', None) or binding_state.health,
            workspace_path=str(plan.workspace_path),
            runtime_ref=runtime.runtime_ref,
            session_ref=runtime.session_ref,
            lifecycle_state=runtime.lifecycle_state,
            desired_state=runtime.desired_state,
            reconcile_state=runtime.reconcile_state,
            binding_source=runtime.binding_source.value,
            terminal_backend=runtime.terminal_backend,
            tmux_socket_name=runtime.tmux_socket_name,
            tmux_socket_path=runtime.tmux_socket_path,
            tmux_window_name=runtime.tmux_window_name,
            tmux_window_id=runtime.tmux_window_id,
            pane_id=runtime.pane_id,
            active_pane_id=runtime.active_pane_id,
            pane_state=runtime.pane_state,
            runtime_pid=runtime.runtime_pid,
            runtime_root=runtime.runtime_root,
            failure_reason='stale_binding_unresolved' if binding_state.agent_action == 'degraded' else None,
            binding_reject_reason=(
                binding_reject_reason
                if binding_state.agent_action in {'launched', 'relaunched', 'degraded'}
                else None
            ),
        )
        duration_ms = (monotonic_ns() - started_ns) / 1_000_000
        _finish_agent_timings(timings_ms, duration_ms=duration_ms)
        return StartAgentExecution(
            agent_result=CcbdStartupAgentResult(
                **result_fields,
                duration_ms=duration_ms,
                provider_prepare_ms=provider_prepare_ms,
                provider_prepare_count=int(bool(provider_prepared)),
                timings_ms=timings_ms,
            ),
            actions_taken=tuple(actions_taken),
            socket_name=binding_state.socket_name or (namespace_socket_path if namespace_pane_id else None),
            runtime_pane_id=binding_state.runtime_pane_id or namespace_pane_id,
            project_socket_active_pane_id=(
                binding_state.project_socket_active_pane_id or namespace_pane_id
            ),
        )
    except Exception as exc:
        _record_failed_agent_result(
            exc,
            started_ns=started_ns,
            timings_ms=timings_ms,
            agent_name=agent_name,
            spec=spec,
            plan=plan,
            binding_reject_reason=binding_reject_reason,
            provider_prepare_ms=provider_prepare_ms,
            provider_prepared=provider_prepared,
        )
        raise


def _pane_identity_is_current(
    record,
    *,
    binding,
    agent_name: str,
    project_id: str,
    style_index: int,
    window_name: str | None,
    namespace_epoch: int | None,
) -> bool:
    if record is None or binding is None:
        return False
    visual = pane_visual(
        project_id=project_id,
        slot_key=agent_name,
        order_index=style_index,
        is_cmd=False,
        role='agent',
    )
    expected = {
        'pane_title': agent_name,
        'agent_label': agent_name,
        'role': 'agent',
        'slot_key': agent_name,
        'project_id': project_id,
        'managed_by': 'ccbd',
        'label_style': visual.label_style,
        'border_style': visual.border_style,
        'active_border_style': visual.active_border_style,
    }
    if any(str(getattr(record, field, '') or '').strip() != value for field, value in expected.items()):
        return False
    if window_name is not None and str(getattr(record, 'ccb_window', '') or '').strip() != window_name:
        return False
    if namespace_epoch is not None and getattr(record, 'namespace_epoch', None) != int(namespace_epoch):
        return False
    ccb_session_id = str(getattr(binding, 'ccb_session_id', '') or '').strip()
    if ccb_session_id and str(getattr(record, 'ccb_session_id', '') or '').strip() != ccb_session_id:
        return False
    return True


def _record_elapsed_ms(timings_ms: dict[str, float], field_name: str, started_ns: int) -> None:
    elapsed_ms = max(0.0, (monotonic_ns() - started_ns) / 1_000_000)
    timings_ms[field_name] = timings_ms.get(field_name, 0.0) + elapsed_ms


def _existing_runtime_matches_attach(existing, attach_kwargs: dict[str, object]) -> bool:
    comparable_fields = (
        'agent_name',
        'workspace_path',
        'backend_type',
        'runtime_ref',
        'session_ref',
        'provider',
        'runtime_root',
        'runtime_pid',
        'terminal_backend',
        'pane_id',
        'active_pane_id',
        'pane_title_marker',
        'pane_state',
        'tmux_socket_name',
        'tmux_socket_path',
        'tmux_window_name',
        'tmux_window_id',
        'session_file',
        'session_id',
        'slot_key',
        'window_id',
        'workspace_epoch',
        'lifecycle_state',
        'managed_by',
    )
    for field_name in comparable_fields:
        if _attach_compare_text(getattr(existing, field_name, None)) != _attach_compare_text(attach_kwargs.get(field_name)):
            return False
    return True


def _attach_compare_text(value: object) -> str:
    return str(value or '').replace('\\', '/')


def _finish_agent_timings(timings_ms: dict[str, float], *, duration_ms: float) -> None:
    # Keep the persisted schema explicit.  A missing stage is ambiguous to
    # downstream benchmark tooling, while a zero means that the stage did not
    # execute for this reuse/launch/failure path.
    for field_name in _AGENT_TIMING_FIELDS:
        timings_ms.setdefault(field_name, 0.0)
    attributed_ms = sum(
        value for field_name, value in timings_ms.items()
        if field_name != 'unattributed'
    )
    timings_ms['unattributed'] = max(0.0, duration_ms - attributed_ms)
    total_ms = sum(timings_ms.values())
    if total_ms > duration_ms and timings_ms['unattributed'] > 0:
        timings_ms['unattributed'] = max(
            0.0,
            timings_ms['unattributed'] - (total_ms - duration_ms) - math.ulp(duration_ms),
        )


def _attach_failed_agent_result(exc: Exception, result: CcbdStartupAgentResult) -> None:
    try:
        setattr(exc, 'ccb_startup_agent_result', result)
        setattr(exc, 'ccb_startup_timings_ms', dict(result.timings_ms or {}))
    except Exception:
        return


def _record_failed_agent_result(
    exc: Exception,
    *,
    started_ns: int,
    timings_ms: dict[str, float],
    agent_name: str,
    spec,
    plan,
    binding_reject_reason: str | None,
    provider_prepare_ms: float,
    provider_prepared: bool,
) -> None:
    duration_ms = max(0.0, (monotonic_ns() - started_ns) / 1_000_000)
    _finish_agent_timings(timings_ms, duration_ms=duration_ms)
    _attach_failed_agent_result(
        exc,
        CcbdStartupAgentResult(
            agent_name=agent_name,
            provider=spec.provider,
            action='failed',
            health='failed',
            workspace_path=str(plan.workspace_path),
            failure_reason=str(exc) or type(exc).__name__,
            binding_reject_reason=binding_reject_reason,
            duration_ms=duration_ms,
            provider_prepare_ms=provider_prepare_ms,
            provider_prepare_count=int(bool(provider_prepared)),
            timings_ms=dict(timings_ms),
        ),
    )


__all__ = ['start_agent_runtime']
