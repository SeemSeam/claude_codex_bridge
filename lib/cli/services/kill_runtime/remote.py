from __future__ import annotations

import time


def request_remote_stop(
    context,
    *,
    force: bool,
    connect_mounted_daemon_fn,
    record_shutdown_intent_fn,
    ccbd_client_cls,
    summary_from_stop_all_payload_fn,
    stop_all_timeout_s: float,
    service_error_cls,
    client_error_cls,
):
    try:
        handle = connect_mounted_daemon_fn(context, allow_restart_stale=False)
    except service_error_cls:
        return None
    if handle is None or handle.client is None:
        return None

    def _record_stop_intent():
        """Record the keeper's intent, but only while the lifecycle carries the stop asked of this mount.

        The daemon writes ``stop_all`` into the lifecycle when it accepts, at the generation of
        the mount that was connected, and keeps both while it unmounts. Under the ownership lock
        that is the proof of its acceptance when its reply is missing, and it is what keeps a
        start that came since, a startup failure or a replacement mount from passing for it.
        """
        generation = getattr(getattr(getattr(handle, 'inspection', None), 'lease', None), 'generation', None)
        generation = generation if isinstance(generation, int) and generation > 0 else None
        return record_shutdown_intent_fn(context, reason='kill', stop_intent='stop_all', generation=generation)

    def _accepted_stop():
        """The daemon's acceptance, proven by the lifecycle when its reply did not arrive whole.

        Without that proof the caller gates the workers itself before any local step.
        """
        if force:
            return None
        try:
            accepted = _record_stop_intent()
        except Exception:
            accepted = False
        if not accepted:
            return None
        return summary_from_stop_all_payload_fn(
            {
                'project_id': context.project.project_id,
                'state': 'unmounted',
                'socket_path': str(context.paths.ccbd_socket_path),
                'forced': False,
                'cleanup_summaries': [],
            }
        )

    if force:
        # A forced stop owes no worker anything: the intent goes first, so nothing mounts the
        # project again while it is torn down, whatever becomes of this connection.
        try:
            record_shutdown_intent_fn(context, reason='kill')
        except Exception:
            return None
    try:
        stop_all_client = (
            ccbd_client_cls(context.paths.ccbd_socket_path, timeout_s=stop_all_timeout_s)
            if isinstance(handle.client, ccbd_client_cls)
            else handle.client
        )
        payload = stop_all_client.stop_all(force=force)
    except Exception as exc:
        accepted = _accepted_stop()
        if accepted is not None:
            return accepted  # The daemon accepted and is unmounting: the caller awaits it.
        if not force and not isinstance(exc, client_error_cls):
            raise
        # A forced stop records its intent first, and that lets the daemon stop before this RPC
        # reaches the socket. Losing that transport is then a normal shutdown race, not a reason
        # to abandon authoritative local cleanup.
        return None
    if not isinstance(payload, dict) or not str(payload.get('state') or '').strip():
        # Not an answer the teardown may rely on: a proven acceptance, or the caller's own gate.
        return _accepted_stop()
    summary = summary_from_stop_all_payload_fn(payload)
    if not force and not summary.refused:
        # The daemon accepted the stop, so the authority that owns the mount is unmounting the
        # project. Only now may the keeper be told to let go, and only for that same stop.
        try:
            _record_stop_intent()
        except Exception:
            pass  # The stop is the daemon's own and under way; only the keeper hears of it late.
    return summary


def resolve_shutdown_summary(
    context,
    *,
    remote_summary,
    force: bool,
    shutdown_daemon_fn,
    await_remote_shutdown_fn,
    service_error_cls,
    kill_summary_cls,
):
    if remote_summary is not None:
        return await_remote_shutdown_fn(context, force=force)
    try:
        return shutdown_daemon_fn(context, force=force)
    except service_error_cls:
        if not force:
            raise
        return kill_summary_cls(
            project_id=context.project.project_id,
            state='unmounted',
            socket_path=str(context.paths.ccbd_socket_path),
            forced=force,
        )


def await_remote_shutdown(
    context,
    *,
    force: bool,
    inspect_daemon_fn,
    lease_health_cls,
    kill_summary_cls,
    timeout_s: float = 2.5,
    expected_pids: tuple[int, ...] = (),
    lease_pid_fn=None,
    keeper_pid_fn=None,
    wait_for_pid_exit_fn=None,
    wait_for_keeper_exit_fn=None,
    is_pid_alive_fn=None,
    terminate_pid_tree_fn=None,
    finalize_shutdown_lifecycle_fn=None,
    shutdown_timeout_s: float = 1.0,
):
    deadline = time.time() + max(0.1, float(timeout_s))
    last_inspection = None
    expected_pid_set = _clean_pid_set(expected_pids)
    daemon_pid = 0
    keeper_pid = 0
    while time.time() < deadline:
        _, _, inspection = inspect_daemon_fn(context)
        last_inspection = inspection
        lease = getattr(inspection, 'lease', None)
        daemon_pid = _remember_daemon_pid(daemon_pid, lease, lease_pid_fn=lease_pid_fn)
        keeper_pid = _remember_keeper_pid(context, keeper_pid, lease, keeper_pid_fn=keeper_pid_fn)
        tracked_exited = _tracked_pid_set_exited(
            _tracked_shutdown_pid_set(expected_pid_set, daemon_pid, keeper_pid),
            is_pid_alive_fn=is_pid_alive_fn,
        )
        if _remote_shutdown_observed(inspection, lease_health_cls=lease_health_cls) and tracked_exited:
            break
        time.sleep(0.05)
    terminated_pids: set[int] = set()
    for pid in sorted(expected_pid_set):
        _terminate_lingering_pid(
            pid,
            wait_for_pid_exit_fn=wait_for_pid_exit_fn,
            is_pid_alive_fn=is_pid_alive_fn,
            terminate_pid_tree_fn=terminate_pid_tree_fn,
            timeout_s=shutdown_timeout_s,
        )
        terminated_pids.add(pid)
    if daemon_pid not in terminated_pids:
        _terminate_lingering_pid(
            daemon_pid,
            wait_for_pid_exit_fn=wait_for_pid_exit_fn,
            is_pid_alive_fn=is_pid_alive_fn,
            terminate_pid_tree_fn=terminate_pid_tree_fn,
            timeout_s=shutdown_timeout_s,
        )
        if daemon_pid > 0:
            terminated_pids.add(daemon_pid)
    if keeper_pid not in terminated_pids:
        _terminate_lingering_keeper(
            context,
            keeper_pid,
            wait_for_keeper_exit_fn=wait_for_keeper_exit_fn,
            is_pid_alive_fn=is_pid_alive_fn,
            terminate_pid_tree_fn=terminate_pid_tree_fn,
            timeout_s=shutdown_timeout_s,
        )
    if finalize_shutdown_lifecycle_fn is not None:
        finalize_shutdown_lifecycle_fn(context)
    try:
        _, _, last_inspection = inspect_daemon_fn(context)
    except Exception:
        pass
    return kill_summary_cls(
        project_id=context.project.project_id,
        state='unmounted' if last_inspection is None else _inspection_phase(last_inspection),
        socket_path=str(context.paths.ccbd_socket_path),
        forced=force,
    )


def _inspection_phase(inspection) -> str:
    phase = str(getattr(inspection, 'phase', '') or '').strip()
    if phase:
        return phase
    lease = getattr(inspection, 'lease', None)
    mount_state = str(getattr(getattr(lease, 'mount_state', None), 'value', '') or '').strip()
    return mount_state or 'unmounted'


def _remote_shutdown_observed(inspection, *, lease_health_cls) -> bool:
    if _inspection_phase(inspection) == 'unmounted':
        return True
    return bool(
        not getattr(inspection, 'socket_connectable', False)
        and getattr(inspection, 'health', None)
        in {
            lease_health_cls.MISSING,
            lease_health_cls.UNMOUNTED,
            lease_health_cls.STALE,
        }
    )


def _remember_daemon_pid(current: int, lease, *, lease_pid_fn) -> int:
    if current > 0 or lease_pid_fn is None:
        return current
    try:
        pid = int(lease_pid_fn(lease) or 0)
    except Exception:
        return current
    return pid if pid > 0 else current


def _remember_keeper_pid(context, current: int, lease, *, keeper_pid_fn) -> int:
    if current > 0 or keeper_pid_fn is None:
        return current
    try:
        pid = int(keeper_pid_fn(context, lease) or 0)
    except Exception:
        return current
    return pid if pid > 0 else current


def _tracked_shutdown_pid_set(expected_pid_set: set[int], daemon_pid: int, keeper_pid: int) -> set[int]:
    return {
        *expected_pid_set,
        int(daemon_pid or 0),
        int(keeper_pid or 0),
    }


def _tracked_pid_set_exited(pids: set[int], *, is_pid_alive_fn) -> bool:
    if is_pid_alive_fn is None:
        return True
    for pid in pids:
        if pid > 0 and is_pid_alive_fn(pid):
            return False
    return True


def _clean_pid_set(pids: tuple[int, ...]) -> set[int]:
    cleaned: set[int] = set()
    for pid in pids:
        try:
            value = int(pid)
        except Exception:
            continue
        if value > 0:
            cleaned.add(value)
    return cleaned


def _terminate_lingering_pid(
    pid: int,
    *,
    wait_for_pid_exit_fn,
    is_pid_alive_fn,
    terminate_pid_tree_fn,
    timeout_s: float,
) -> None:
    if pid <= 0 or is_pid_alive_fn is None or terminate_pid_tree_fn is None:
        return
    if not is_pid_alive_fn(pid):
        return
    if wait_for_pid_exit_fn is not None and wait_for_pid_exit_fn(pid, timeout_s=timeout_s):
        return
    terminate_pid_tree_fn(pid, timeout_s=timeout_s, is_pid_alive_fn=is_pid_alive_fn)


def _terminate_lingering_keeper(
    context,
    pid: int,
    *,
    wait_for_keeper_exit_fn,
    is_pid_alive_fn,
    terminate_pid_tree_fn,
    timeout_s: float,
) -> None:
    if pid <= 0 or is_pid_alive_fn is None or terminate_pid_tree_fn is None:
        return
    if not is_pid_alive_fn(pid):
        return
    if wait_for_keeper_exit_fn is not None and wait_for_keeper_exit_fn(context, timeout_s=timeout_s):
        return
    terminate_pid_tree_fn(pid, timeout_s=timeout_s, is_pid_alive_fn=is_pid_alive_fn)


__all__ = ['await_remote_shutdown', 'request_remote_stop', 'resolve_shutdown_summary']
