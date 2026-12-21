"""Read-only, fail-closed safety guards for R3 cleanup preview and execution boundaries.

Inspects a resolved ``ResourceProject`` strictly read-only without creating locks,
directories, identities, or clients, without connecting to sockets, without running
subprocesses, without reading provider transcripts/history or auth/credentials, and
without scanning the machine.

Returns ``dict[str, int]`` mapping static codes from ``BLOCKER_REASON_CODES`` to
positive counts; an empty dict means all cleanup guards passed.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import errno
import json
import math
import os
from pathlib import Path
import stat
from typing import TYPE_CHECKING, Any

from project.identity_store import PROJECT_IDENTITY_FILENAME
from storage.path_helpers import (
    RUNTIME_ROOT_MARKER_FILENAME,
    RUNTIME_ROOT_REF_FILENAME,
)

from . import discovery
from . import memory
from . import process_roots

if TYPE_CHECKING:
    from .discovery import ResourceProject
    from .process_source import ProcessSource


BLOCKER_REASON_CODES: frozenset[str] = frozenset(
    {
        # Identity / runtime trust
        'project_identity_missing',
        'project_identity_conflict',
        'project_identity_relocated',
        'project_identity_untrusted',
        'project_runtime_untrusted',
        'project_untrusted',
        # Stop intent / online / socket
        'stop_intent_missing',
        'daemon_running',
        'daemon_socket_present',
        # Agent
        'agent_active',
        'agent_state_corrupt',
        # Work / queues / executions / pending delivery
        'pending_jobs_exist',
        'pending_queue_items',
        'active_executions_exist',
        'pending_delivery',
        # Ledger / metadata integrity
        'ledger_corrupt',
        'metadata_project_mismatch',
        # Incomplete evidence / safety boundaries
        'platform_unsupported',
        'metadata_symlink',
        'permission_denied',
        'incomplete_evidence',
    }
)

MAX_AGENTS = process_roots.MAX_AGENTS
MAX_TARGETS = 1024
MAX_TARGET_DEPTH = 16
MAX_EXECUTIONS = 4096
MAX_LEASES = 1024
MAX_MAILBOXES = 1024
MAX_LEDGER_BYTES = 32 * 1024 * 1024
MAX_LEDGER_LINE_BYTES = 1024 * 1024
MAX_LEDGER_LINES = 200_000
MAX_TRACKED_IDS = 100_000

_PID_REUSE_GRACE_SECONDS = 5.0

_CCBD_SCHEMA_VERSIONS = frozenset({1, 2})
_AGENT_RUNTIME_SCHEMA_VERSIONS = frozenset({1, 2})
_SCHEMA_V1 = frozenset({1})

_ACTIVE_LIFECYCLE_PHASES = frozenset({'starting', 'mounted', 'stopping'})
_INACTIVE_LIFECYCLE_PHASES = frozenset({'unmounted', 'failed'})

_ACTIVE_AGENT_STATES = frozenset(
    {
        'starting',
        'idle',
        'busy',
        'degraded',
        'stopping',
        'running',
        'hibernated',
        'quiescing',
        'waking',
    }
)
_INACTIVE_AGENT_STATES = frozenset({'stopped', 'failed'})
_STOPPED_DESIRED_STATES = frozenset({'', 'stopped', 'unmounted'})
_STOPPED_PANE_STATES = frozenset({'', 'dead', 'stopped', 'unmounted', 'exited', 'missing', 'none'})
_STOPPED_AGENT_LIFECYCLE_STATES = frozenset({'', 'stopped', 'unmounted', 'exited', 'offline', 'dead', 'failed'})

_TERMINAL_JOB_STATUSES = frozenset({'completed', 'cancelled', 'failed', 'incomplete'})
_PENDING_JOB_STATUSES = frozenset({'accepted', 'queued', 'running'})

_TERMINAL_MESSAGE_STATES = frozenset({'completed', 'incomplete', 'failed', 'cancelled', 'dead_letter'})
_PENDING_MESSAGE_STATES = frozenset({'created', 'queued', 'dispatching', 'running'})
_DELIVERY_MESSAGE_STATES = frozenset({'partially_replied'})

_TERMINAL_ATTEMPT_STATES = frozenset({'completed', 'incomplete', 'failed', 'cancelled', 'superseded', 'dead_letter'})
_PENDING_ATTEMPT_STATES = frozenset({'pending', 'delivering', 'running', 'waiting_completion', 'stalled', 'runtime_dead'})
_DELIVERY_ATTEMPT_STATES = frozenset({'reply_ready'})

_TERMINAL_CALLBACK_STATES = frozenset({'done', 'failed', 'timed_out'})
_PENDING_CALLBACK_STATES = frozenset({'pending', 'child_completed', 'continuation_submitted'})

_TERMINAL_FOLLOWUP_STATUSES = frozenset({'injected', 'rejected', 'too_late', 'terminal'})
_PENDING_FOLLOWUP_STATUSES = frozenset({'accepted'})

_TERMINAL_INBOUND_STATUSES = frozenset({'consumed', 'superseded', 'abandoned'})
_PENDING_INBOUND_STATUSES = frozenset({'created', 'queued', 'delivering'})

_ACTIVE_MAILBOX_STATES = frozenset({'delivering', 'blocked', 'recovering', 'degraded'})
_ACTIVE_LEASE_STATES = frozenset({'acquired', 'expired', 'orphaned'})

_TERMINAL_DRAIN_STATUSES = frozenset({'timed_out', 'rejected_queue_full', 'retired'})
_PENDING_DRAIN_STATUSES = frozenset({'pending', 'waiting', 'idle_ready'})

_CODEX_PID_FILES = ('app-server.pid', 'bridge.pid', 'codex.pid')
_CCBD_SOCKET_FILES = ('ccbd.sock', 'tmux.sock', 'control-plane-endpoint.json')
_RESIDENCY_GUARD_FILENAME = 'residency-guard.json'
_MAX_PROVIDER_STATE_ENTRIES = 64


@dataclass(frozen=True)
class _ValidatedScope:
    project_id: str
    project_root: Path
    ccb_dir: Path
    runtime_root: Path
    relocated: bool


def cleanup_blockers(project: ResourceProject) -> dict[str, int]:
    """Return static cleanup blocker reason counts for ``project`` strictly read-only.

    An empty dict indicates all cleanup safety guards passed.
    """
    blockers: dict[str, int] = {}
    if not process_roots._SUPPORTS_DIR_FD:
        _record(blockers, 'platform_unsupported')
        return blockers

    validated = _validate_project_scope(project, blockers)
    if validated is None:
        return blockers

    ccb_fd, ccb_st, ccb_err = process_roots._open_dir_nofollow(validated.ccb_dir)
    if ccb_err is not None or ccb_fd is None or ccb_st is None:
        _record_anchor_open_error(blockers, ccb_err)
        return blockers

    runtime_fd: int | None = None
    runtime_st: os.stat_result | None = None
    try:
        if not _verify_on_disk_identity(ccb_fd, ccb_st, validated, blockers):
            return blockers

        if validated.relocated:
            runtime_fd, runtime_st, rt_err = process_roots._open_dir_nofollow(validated.runtime_root)
            if rt_err is not None or runtime_fd is None or runtime_st is None:
                _record_runtime_open_error(blockers, rt_err)
                return blockers
            if not _verify_relocated_runtime(ccb_fd, ccb_st, runtime_fd, runtime_st, validated, blockers):
                return blockers
        else:
            if not _verify_in_project_runtime_ref(ccb_fd, ccb_st, blockers):
                return blockers
            runtime_fd = ccb_fd
            runtime_st = ccb_st

        source = _native_process_source()
        _check_ccbd_state(runtime_fd, runtime_st, validated, source, blockers)
        _check_agents_state(runtime_fd, runtime_st, validated, source, blockers)
        _check_external_sockets(ccb_fd, ccb_st, validated, blockers)
    finally:
        if runtime_fd is not None and runtime_fd != ccb_fd:
            os.close(runtime_fd)
        os.close(ccb_fd)

    return blockers


def _native_process_source() -> ProcessSource | None:
    return memory._native_source()


def _record(blockers: dict[str, int], reason: str) -> None:
    code = reason if reason in BLOCKER_REASON_CODES else 'incomplete_evidence'
    blockers[code] = blockers.get(code, 0) + 1


def _record_anchor_open_error(blockers: dict[str, int], err: str | None) -> None:
    if err == 'missing':
        _record(blockers, 'project_identity_missing')
    elif err == 'symlink':
        _record(blockers, 'metadata_symlink')
    elif err == 'permission':
        _record(blockers, 'permission_denied')
    else:
        _record(blockers, 'project_identity_untrusted')


def _record_runtime_open_error(blockers: dict[str, int], err: str | None) -> None:
    if err == 'symlink':
        _record(blockers, 'metadata_symlink')
    elif err == 'permission':
        _record(blockers, 'permission_denied')
    else:
        _record(blockers, 'project_runtime_untrusted')


def _record_dir_error(blockers: dict[str, int], err: str | None) -> None:
    if err == 'symlink':
        _record(blockers, 'metadata_symlink')
    elif err == 'permission':
        _record(blockers, 'permission_denied')
    else:
        _record(blockers, 'incomplete_evidence')


def _record_file_error(blockers: dict[str, int], err: str | None, *, corrupt_code: str) -> None:
    if err == 'symlink':
        _record(blockers, 'metadata_symlink')
    elif err == 'permission':
        _record(blockers, 'permission_denied')
    elif err in {'unreadable', 'cross_device', 'oversized'}:
        _record(blockers, 'incomplete_evidence')
    else:
        _record(blockers, corrupt_code)


def _validate_project_scope(project: object, blockers: dict[str, int]) -> _ValidatedScope | None:
    identity_status = getattr(project, 'identity_status', None)
    if identity_status in {'missing', 'conflict', 'relocated'}:
        _record(blockers, f'project_identity_{identity_status}')
    elif identity_status != 'ok':
        _record(blockers, 'project_identity_untrusted')

    runtime_status = getattr(project, 'runtime_status', 'in_project')
    if not isinstance(runtime_status, str) or (
        runtime_status not in {'in_project', 'ok'}
        and not (runtime_status == 'skipped' and identity_status != 'ok')
    ):
        _record(blockers, 'project_runtime_untrusted')

    project_id = getattr(project, 'project_id', None)
    if not isinstance(project_id, str) or process_roots._PROJECT_ID_RE.fullmatch(project_id) is None:
        if not any(code.startswith('project_identity_') for code in blockers):
            _record(blockers, 'project_identity_untrusted')
        project_id = None

    project_root = process_roots._parse_abs_path(getattr(project, 'project_root', None))
    ccb_dir = process_roots._parse_abs_path(getattr(project, 'ccb_dir', None))
    if (
        project_root is None
        or ccb_dir is None
        or process_roots._lexical_norm(ccb_dir) != process_roots._lexical_norm(project_root / '.ccb')
    ):
        if not any(code.startswith('project_identity_') for code in blockers):
            _record(blockers, 'project_identity_untrusted')

    runtime_root = _parse_runtime_root_scope(project, ccb_dir, runtime_status, blockers)

    raw_errors = getattr(project, 'errors_by_reason', None)
    has_project_errors = raw_errors is not None and (not isinstance(raw_errors, dict) or any(raw_errors.values()))
    if (getattr(project, 'trusted', False) is not True or has_project_errors) and not blockers:
        _record(blockers, 'project_untrusted')

    if blockers or project_id is None or project_root is None or ccb_dir is None or runtime_root is None:
        return None
    return _ValidatedScope(
        project_id=project_id,
        project_root=project_root,
        ccb_dir=ccb_dir,
        runtime_root=runtime_root,
        relocated=runtime_status == 'ok',
    )


def _parse_runtime_root_scope(
    project: object,
    ccb_dir: Path | None,
    runtime_status: object,
    blockers: dict[str, int],
) -> Path | None:
    def _fail_runtime() -> None:
        if 'project_runtime_untrusted' not in blockers:
            _record(blockers, 'project_runtime_untrusted')

    roots_runtime: Path | None = None
    raw_roots = getattr(project, 'roots', ())
    if raw_roots is not None:
        if not isinstance(raw_roots, (tuple, list)):
            _fail_runtime()
            return None
        for item in raw_roots:
            try:
                kind, raw_path = item
            except (TypeError, ValueError):
                _fail_runtime()
                return None
            parsed = process_roots._parse_abs_path(raw_path) if isinstance(kind, str) and kind.strip() else None
            if parsed is None:
                _fail_runtime()
                return None
            if kind == 'runtime':
                if roots_runtime is not None and process_roots._lexical_norm(roots_runtime) != process_roots._lexical_norm(parsed):
                    _fail_runtime()
                    return None
                roots_runtime = parsed

    explicit_runtime = getattr(project, 'runtime_root', None)
    if explicit_runtime is not None:
        parsed_runtime = process_roots._parse_abs_path(explicit_runtime)
        if parsed_runtime is None or (
            roots_runtime is not None
            and process_roots._lexical_norm(roots_runtime) != process_roots._lexical_norm(parsed_runtime)
        ):
            _fail_runtime()
            return None
        runtime_root = parsed_runtime
    else:
        runtime_root = roots_runtime if roots_runtime is not None else ccb_dir

    if runtime_root is not None and ccb_dir is not None:
        same_lexical = process_roots._lexical_norm(runtime_root) == process_roots._lexical_norm(ccb_dir)
        if (runtime_status == 'in_project' and not same_lexical) or (runtime_status == 'ok' and same_lexical):
            _fail_runtime()
            return None
    return runtime_root


def _verify_on_disk_identity(
    ccb_fd: int,
    ccb_st: os.stat_result,
    validated: _ValidatedScope,
    blockers: dict[str, int],
) -> bool:
    payload, _mtime, err = process_roots._read_json_nofollow(ccb_fd, ccb_st.st_dev, PROJECT_IDENTITY_FILENAME)
    if err == 'missing':
        _record(blockers, 'project_identity_missing')
        return False
    if err is not None or payload is None:
        _record_file_error(blockers, err, corrupt_code='project_identity_untrusted')
        return False

    identity = discovery._parse_identity_record(payload)
    if identity is None:
        _record(blockers, 'project_identity_untrusted')
        return False
    if identity.project_id != validated.project_id:
        _record(blockers, 'project_identity_conflict')
        return False

    binding = discovery._verify_identity_binding(identity, validated.project_root)
    if binding == 'ok':
        return True
    _record(blockers, 'project_identity_relocated' if binding == 'relocated' else 'project_identity_conflict')
    return False


def _verify_in_project_runtime_ref(ccb_fd: int, ccb_st: os.stat_result, blockers: dict[str, int]) -> bool:
    status = _lstat_entry_status(ccb_fd, RUNTIME_ROOT_REF_FILENAME)
    if status == 'missing':
        return True
    if status == 'symlink':
        _record(blockers, 'metadata_symlink')
    elif status == 'permission':
        _record(blockers, 'permission_denied')
    elif status == 'unreadable':
        _record(blockers, 'incomplete_evidence')
    else:
        _record(blockers, 'project_runtime_untrusted')
    return False


def _verify_relocated_runtime(
    ccb_fd: int,
    ccb_st: os.stat_result,
    runtime_fd: int,
    runtime_st: os.stat_result,
    validated: _ValidatedScope,
    blockers: dict[str, int],
) -> bool:
    if os.path.samestat(ccb_st, runtime_st):
        _record(blockers, 'project_runtime_untrusted')
        return False

    ref_payload, _mtime, ref_err = process_roots._read_json_nofollow(
        ccb_fd,
        ccb_st.st_dev,
        RUNTIME_ROOT_REF_FILENAME,
    )
    if ref_err not in (None, 'missing'):
        _record_file_error(blockers, ref_err, corrupt_code='project_runtime_untrusted')
        return False
    if ref_payload is not None:
        candidate, parse_err = discovery._parse_runtime_ref_payload(ref_payload, validated.project_id)
        if parse_err is not None or candidate is None:
            _record(blockers, 'project_runtime_untrusted')
            return False
        if discovery._lstat_kind(candidate) == 'symlink':
            _record(blockers, 'metadata_symlink')
            return False
        verified, base_err = discovery._resolve_under_allowed_runtime_bases(candidate, validated.project_id)
        if base_err == 'runtime_root_symlink':
            _record(blockers, 'metadata_symlink')
            return False
        if base_err is not None or verified is None or not discovery._same_existing_dir(verified, validated.runtime_root):
            _record(blockers, 'project_runtime_untrusted')
            return False

    marker_payload, _mtime, marker_err = process_roots._read_json_nofollow(
        runtime_fd,
        runtime_st.st_dev,
        RUNTIME_ROOT_MARKER_FILENAME,
    )
    if marker_err == 'missing':
        _record(blockers, 'project_runtime_untrusted')
        return False
    if marker_err is not None or marker_payload is None:
        _record_file_error(blockers, marker_err, corrupt_code='project_runtime_untrusted')
        return False

    check_err = discovery._check_runtime_marker_payload(
        marker_payload,
        runtime_root=validated.runtime_root,
        project_root=validated.project_root,
        ccb_dir=validated.ccb_dir,
        expected_project_id=validated.project_id,
    )
    if check_err is not None:
        _record(blockers, 'project_runtime_untrusted')
        return False
    return True


def _check_ccbd_state(
    runtime_fd: int,
    runtime_st: os.stat_result,
    validated: _ValidatedScope,
    source: ProcessSource | None,
    blockers: dict[str, int],
) -> None:
    ccbd_fd, ccbd_st, err = process_roots._open_subdir_nofollow(runtime_fd, runtime_st.st_dev, 'ccbd')
    if err == 'missing':
        return
    if err is not None or ccbd_fd is None or ccbd_st is None:
        _record_dir_error(blockers, err)
        return

    ccbd_path = validated.runtime_root / 'ccbd'
    try:
        for sock_name in _CCBD_SOCKET_FILES:
            _check_socket_entry(ccbd_fd, sock_name, blockers)

        _check_lifecycle(ccbd_fd, ccbd_st.st_dev, validated, source, blockers)
        _check_shutdown_intent(ccbd_fd, ccbd_st.st_dev, validated, blockers)
        _check_lease(ccbd_fd, ccbd_st.st_dev, validated, source, blockers)
        _check_keeper(ccbd_fd, ccbd_st.st_dev, validated, source, blockers)
        _check_reload_handoff(ccbd_fd, ccbd_st.st_dev, validated, blockers)
        _check_reload_drain(ccbd_fd, ccbd_st.st_dev, blockers)

        _check_executions(ccbd_fd, ccbd_st.st_dev, ccbd_path, blockers)
        _check_delivery_leases(ccbd_fd, ccbd_st.st_dev, ccbd_path, blockers)
        _check_mailboxes(ccbd_fd, ccbd_st.st_dev, ccbd_path, blockers)
        _check_subdir_ledger(
            ccbd_fd,
            ccbd_st.st_dev,
            'callbacks',
            'edges.jsonl',
            id_field='edge_id',
            status_field='state',
            terminal_statuses=_TERMINAL_CALLBACK_STATES,
            non_terminal_statuses=frozenset(),
            non_terminal_code='pending_delivery',
            delivery_statuses=_PENDING_CALLBACK_STATES,
            blockers=blockers,
        )
        _check_jsonl_ledger(
            ccbd_fd,
            ccbd_st.st_dev,
            'active-followups.jsonl',
            id_field='followup_id',
            status_field='status',
            terminal_statuses=_TERMINAL_FOLLOWUP_STATUSES,
            non_terminal_statuses=frozenset(),
            non_terminal_code='pending_delivery',
            delivery_statuses=_PENDING_FOLLOWUP_STATUSES,
            blockers=blockers,
        )
        _check_subdir_ledger(
            ccbd_fd,
            ccbd_st.st_dev,
            'messages',
            'messages.jsonl',
            id_field='message_id',
            status_field='message_state',
            terminal_statuses=_TERMINAL_MESSAGE_STATES,
            non_terminal_statuses=_PENDING_MESSAGE_STATES,
            non_terminal_code='pending_jobs_exist',
            delivery_statuses=_DELIVERY_MESSAGE_STATES,
            blockers=blockers,
        )
        _check_subdir_ledger(
            ccbd_fd,
            ccbd_st.st_dev,
            'attempts',
            'attempts.jsonl',
            id_field='attempt_id',
            status_field='attempt_state',
            terminal_statuses=_TERMINAL_ATTEMPT_STATES,
            non_terminal_statuses=_PENDING_ATTEMPT_STATES,
            non_terminal_code='pending_jobs_exist',
            delivery_statuses=_DELIVERY_ATTEMPT_STATES,
            blockers=blockers,
        )
        _check_target_jobs(ccbd_fd, ccbd_st.st_dev, ccbd_path, validated.project_id, blockers)
    finally:
        os.close(ccbd_fd)


def _read_ccbd_record(
    ccbd_fd: int,
    ccbd_dev: int,
    filename: str,
    *,
    record_type: str,
    project_id: str | None,
    blockers: dict[str, int],
) -> tuple[dict[str, Any] | None, float | None]:
    payload, mtime, err = process_roots._read_json_nofollow(ccbd_fd, ccbd_dev, filename)
    if err == 'missing':
        return None, None
    if err is not None or payload is None or mtime is None:
        _record_file_error(blockers, err, corrupt_code='ledger_corrupt')
        return None, None
    if (
        not process_roots._valid_schema_version(payload.get('schema_version'), _CCBD_SCHEMA_VERSIONS)
        or payload.get('record_type') != record_type
    ):
        _record(blockers, 'ledger_corrupt')
        return None, None
    if project_id is not None and not process_roots._matches_project_id(payload.get('project_id'), project_id):
        _record(blockers, 'metadata_project_mismatch')
        return None, None
    return payload, mtime


def _check_lifecycle(
    ccbd_fd: int,
    ccbd_dev: int,
    validated: _ValidatedScope,
    source: ProcessSource | None,
    blockers: dict[str, int],
) -> None:
    payload, mtime = _read_ccbd_record(
        ccbd_fd,
        ccbd_dev,
        'lifecycle.json',
        record_type='ccbd_lifecycle',
        project_id=validated.project_id,
        blockers=blockers,
    )
    if payload is None or mtime is None:
        return

    desired_state = payload.get('desired_state')
    if desired_state == 'running':
        _record(blockers, 'stop_intent_missing')
    elif desired_state != 'stopped':
        _record(blockers, 'ledger_corrupt')

    phase = payload.get('phase')
    phase_active = isinstance(phase, str) and phase in _ACTIVE_LIFECYCLE_PHASES
    if phase_active:
        _record(blockers, 'daemon_running')
    elif not isinstance(phase, str) or phase not in _INACTIVE_LIFECYCLE_PHASES:
        _record(blockers, 'ledger_corrupt')

    owner_pid, owner_ok = process_roots._parse_pid(payload.get('owner_pid'), required=False)
    keeper_pid, keeper_ok = process_roots._parse_pid(payload.get('keeper_pid'), required=False)
    if not owner_ok or not keeper_ok:
        _record(blockers, 'ledger_corrupt')
    elif not phase_active and _any_pid_active((owner_pid, keeper_pid), recorded_mtime=mtime, process_source=source):
        _record(blockers, 'daemon_running')

    _validate_socket_path_field(payload.get('socket_path'), blockers)


def _check_shutdown_intent(
    ccbd_fd: int,
    ccbd_dev: int,
    validated: _ValidatedScope,
    blockers: dict[str, int],
) -> None:
    payload, _mtime = _read_ccbd_record(
        ccbd_fd,
        ccbd_dev,
        'shutdown-intent.json',
        record_type='ccbd_shutdown_intent',
        project_id=validated.project_id,
        blockers=blockers,
    )
    if payload is None:
        return
    _req_pid, pid_ok = process_roots._parse_pid(payload.get('requested_by_pid'), required=True)
    requested_at = payload.get('requested_at')
    reason = payload.get('reason')
    if (
        not pid_ok
        or not isinstance(requested_at, str)
        or not requested_at.strip()
        or not isinstance(reason, str)
        or not reason.strip()
    ):
        _record(blockers, 'ledger_corrupt')


def _check_lease(
    ccbd_fd: int,
    ccbd_dev: int,
    validated: _ValidatedScope,
    source: ProcessSource | None,
    blockers: dict[str, int],
) -> None:
    payload, mtime = _read_ccbd_record(
        ccbd_fd,
        ccbd_dev,
        'lease.json',
        record_type='ccbd_lease',
        project_id=validated.project_id,
        blockers=blockers,
    )
    if payload is None or mtime is None:
        return

    mount_state = payload.get('mount_state')
    mounted = mount_state == 'mounted'
    if mounted:
        _record(blockers, 'daemon_running')
    elif mount_state != 'unmounted':
        _record(blockers, 'ledger_corrupt')

    ccbd_pid, ccbd_ok = process_roots._parse_pid(payload.get('ccbd_pid'), required=True)
    keeper_pid, keeper_ok = process_roots._parse_pid(payload.get('keeper_pid'), required=False)
    if not ccbd_ok or not keeper_ok or ccbd_pid is None:
        _record(blockers, 'ledger_corrupt')
    elif not mounted and _any_pid_active((ccbd_pid, keeper_pid), recorded_mtime=mtime, process_source=source):
        _record(blockers, 'daemon_running')

    _validate_socket_path_field(payload.get('socket_path'), blockers)


def _check_keeper(
    ccbd_fd: int,
    ccbd_dev: int,
    validated: _ValidatedScope,
    source: ProcessSource | None,
    blockers: dict[str, int],
) -> None:
    payload, mtime = _read_ccbd_record(
        ccbd_fd,
        ccbd_dev,
        'keeper.json',
        record_type='ccbd_keeper',
        project_id=validated.project_id,
        blockers=blockers,
    )
    if payload is None or mtime is None:
        return

    keeper_pid, pid_ok = process_roots._parse_pid(payload.get('keeper_pid'), required=True)
    if not pid_ok or keeper_pid is None:
        _record(blockers, 'ledger_corrupt')
        return

    state = payload.get('state')
    if state == 'running':
        _record(blockers, 'daemon_running')
    elif state == 'stopped':
        if _is_pid_active(keeper_pid, recorded_mtime=mtime, process_source=source):
            _record(blockers, 'daemon_running')
    else:
        _record(blockers, 'ledger_corrupt')


def _check_reload_handoff(
    ccbd_fd: int,
    ccbd_dev: int,
    validated: _ValidatedScope,
    blockers: dict[str, int],
) -> None:
    payload, _mtime = _read_ccbd_record(
        ccbd_fd,
        ccbd_dev,
        'reload-handoff.json',
        record_type='ccbd_reload_handoff',
        project_id=validated.project_id,
        blockers=blockers,
    )
    if payload is not None:
        _record(blockers, 'daemon_running')


def _check_reload_drain(ccbd_fd: int, ccbd_dev: int, blockers: dict[str, int]) -> None:
    payload, _mtime = _read_ccbd_record(
        ccbd_fd,
        ccbd_dev,
        'reload-drain.json',
        record_type='ccbd_reload_drain_queue',
        project_id=None,
        blockers=blockers,
    )
    if payload is None:
        return

    records = payload.get('records')
    if not isinstance(records, list):
        _record(blockers, 'ledger_corrupt')
        return

    corrupt = False
    for item in records:
        if not isinstance(item, dict) or not isinstance(item.get('status'), str):
            corrupt = True
            continue
        status = item['status'].strip().lower()
        if status in _PENDING_DRAIN_STATUSES:
            _record(blockers, 'pending_queue_items')
        elif status not in _TERMINAL_DRAIN_STATUSES:
            corrupt = True
    if corrupt:
        _record(blockers, 'ledger_corrupt')


def _iter_subdir_json_files(
    parent_fd: int,
    parent_dev: int,
    parent_path: Path,
    subdir_name: str,
    *,
    max_entries: int,
    blockers: dict[str, int],
) -> Iterator[dict[str, Any]]:
    sub_fd, sub_st, err = process_roots._open_subdir_nofollow(parent_fd, parent_dev, subdir_name)
    if err == 'missing':
        return
    if err is not None or sub_fd is None or sub_st is None:
        _record_dir_error(blockers, err)
        return

    try:
        names, truncated, list_err = process_roots._list_dir_bounded(
            sub_fd,
            parent_path / subdir_name,
            sub_st,
            max_entries=max_entries,
        )
        if list_err is not None:
            _record_dir_error(blockers, list_err)
            return
        if truncated:
            _record(blockers, 'incomplete_evidence')

        for name in names:
            kind = process_roots._lstat_entry_kind(sub_fd, name)
            if kind == 'missing':
                continue
            if kind == 'symlink':
                _record(blockers, 'metadata_symlink')
                continue
            if kind == 'permission':
                _record(blockers, 'permission_denied')
                continue
            if kind in {'unreadable', 'dir'}:
                _record(blockers, 'incomplete_evidence')
                continue
            if not name.endswith('.json'):
                continue

            payload, _mtime, read_err = process_roots._read_json_nofollow(sub_fd, sub_st.st_dev, name)
            if read_err == 'missing':
                continue
            if read_err is not None or payload is None:
                _record_file_error(blockers, read_err, corrupt_code='ledger_corrupt')
                continue
            yield payload
    finally:
        os.close(sub_fd)


def _check_executions(ccbd_fd: int, ccbd_dev: int, ccbd_path: Path, blockers: dict[str, int]) -> None:
    for payload in _iter_subdir_json_files(
        ccbd_fd,
        ccbd_dev,
        ccbd_path,
        'executions',
        max_entries=MAX_EXECUTIONS,
        blockers=blockers,
    ):
        _record(blockers, 'active_executions_exist')
        pending_items = payload.get('pending_items')
        if pending_items is not None and not isinstance(pending_items, list):
            _record(blockers, 'ledger_corrupt')
        elif payload.get('pending_decision') is not None or (isinstance(pending_items, list) and pending_items):
            _record(blockers, 'pending_delivery')


def _check_delivery_leases(ccbd_fd: int, ccbd_dev: int, ccbd_path: Path, blockers: dict[str, int]) -> None:
    for payload in _iter_subdir_json_files(
        ccbd_fd,
        ccbd_dev,
        ccbd_path,
        'leases',
        max_entries=MAX_LEASES,
        blockers=blockers,
    ):
        if (
            not process_roots._valid_schema_version(payload.get('schema_version'), _SCHEMA_V1)
            or payload.get('record_type') != 'delivery_lease'
        ):
            _record(blockers, 'ledger_corrupt')
            continue
        lease_state = payload.get('lease_state')
        if lease_state == 'released':
            continue
        if isinstance(lease_state, str) and lease_state in _ACTIVE_LEASE_STATES:
            _record(blockers, 'pending_queue_items')
        else:
            _record(blockers, 'ledger_corrupt')


def _check_mailboxes(ccbd_fd: int, ccbd_dev: int, ccbd_path: Path, blockers: dict[str, int]) -> None:
    mailboxes_fd, mailboxes_st, err = process_roots._open_subdir_nofollow(ccbd_fd, ccbd_dev, 'mailboxes')
    if err == 'missing':
        return
    if err is not None or mailboxes_fd is None or mailboxes_st is None:
        _record_dir_error(blockers, err)
        return

    try:
        names, truncated, list_err = process_roots._list_dir_bounded(
            mailboxes_fd,
            ccbd_path / 'mailboxes',
            mailboxes_st,
            max_entries=MAX_MAILBOXES,
        )
        if list_err is not None:
            _record_dir_error(blockers, list_err)
            return
        if truncated:
            _record(blockers, 'incomplete_evidence')

        for owner_name in names:
            kind = process_roots._lstat_entry_kind(mailboxes_fd, owner_name)
            if kind == 'missing':
                continue
            if kind == 'symlink':
                _record(blockers, 'metadata_symlink')
                continue
            if kind == 'permission':
                _record(blockers, 'permission_denied')
                continue
            if kind == 'unreadable':
                _record(blockers, 'incomplete_evidence')
                continue
            if kind != 'dir':
                continue

            owner_fd, owner_st, owner_err = process_roots._open_subdir_nofollow(
                mailboxes_fd,
                mailboxes_st.st_dev,
                owner_name,
            )
            if owner_err == 'missing':
                continue
            if owner_err is not None or owner_fd is None or owner_st is None:
                _record_dir_error(blockers, owner_err)
                continue
            try:
                _check_one_mailbox(owner_fd, owner_st.st_dev, blockers)
            finally:
                os.close(owner_fd)
    finally:
        os.close(mailboxes_fd)


def _check_one_mailbox(owner_fd: int, owner_dev: int, blockers: dict[str, int]) -> None:
    payload, _mtime, err = process_roots._read_json_nofollow(owner_fd, owner_dev, 'mailbox.json')
    if err not in (None, 'missing'):
        _record_file_error(blockers, err, corrupt_code='ledger_corrupt')
    elif payload is not None:
        if (
            not process_roots._valid_schema_version(payload.get('schema_version'), _SCHEMA_V1)
            or payload.get('record_type') != 'mailbox_record'
        ):
            _record(blockers, 'ledger_corrupt')
        else:
            corrupt = False
            queue_blocked = False

            mailbox_state = payload.get('mailbox_state')
            if isinstance(mailbox_state, str) and mailbox_state in _ACTIVE_MAILBOX_STATES:
                queue_blocked = True
            elif mailbox_state != 'idle':
                corrupt = True

            queue_depth = payload.get('queue_depth', 0)
            if isinstance(queue_depth, bool) or not isinstance(queue_depth, int) or queue_depth < 0:
                corrupt = True
            elif queue_depth > 0:
                queue_blocked = True

            active_event = payload.get('active_inbound_event_id')
            if active_event is not None:
                if not isinstance(active_event, str):
                    corrupt = True
                elif active_event.strip():
                    queue_blocked = True

            if queue_blocked:
                _record(blockers, 'pending_queue_items')

            pending_reply_count = payload.get('pending_reply_count', 0)
            if isinstance(pending_reply_count, bool) or not isinstance(pending_reply_count, int) or pending_reply_count < 0:
                corrupt = True
            elif pending_reply_count > 0:
                _record(blockers, 'pending_delivery')

            if corrupt:
                _record(blockers, 'ledger_corrupt')

    _check_jsonl_ledger(
        owner_fd,
        owner_dev,
        'inbox.jsonl',
        id_field='inbound_event_id',
        status_field='status',
        terminal_statuses=_TERMINAL_INBOUND_STATUSES,
        non_terminal_statuses=_PENDING_INBOUND_STATUSES,
        non_terminal_code='pending_queue_items',
        delivery_event_type_field='event_type',
        delivery_event_types=frozenset({'task_reply'}),
        blockers=blockers,
    )


def _check_subdir_ledger(
    parent_fd: int,
    parent_dev: int,
    subdir_name: str,
    filename: str,
    *,
    id_field: str,
    status_field: str,
    terminal_statuses: frozenset[str],
    non_terminal_statuses: frozenset[str],
    non_terminal_code: str,
    delivery_statuses: frozenset[str] = frozenset(),
    blockers: dict[str, int],
) -> None:
    sub_fd, sub_st, err = process_roots._open_subdir_nofollow(parent_fd, parent_dev, subdir_name)
    if err == 'missing':
        return
    if err is not None or sub_fd is None or sub_st is None:
        _record_dir_error(blockers, err)
        return
    try:
        _check_jsonl_ledger(
            sub_fd,
            sub_st.st_dev,
            filename,
            id_field=id_field,
            status_field=status_field,
            terminal_statuses=terminal_statuses,
            non_terminal_statuses=non_terminal_statuses,
            non_terminal_code=non_terminal_code,
            delivery_statuses=delivery_statuses,
            blockers=blockers,
        )
    finally:
        os.close(sub_fd)


def _check_target_jobs(ccbd_fd: int, ccbd_dev: int, ccbd_path: Path, project_id: str, blockers: dict[str, int]) -> None:
    targets_fd, targets_st, err = process_roots._open_subdir_nofollow(ccbd_fd, ccbd_dev, 'targets')
    if err == 'missing':
        return
    if err is not None or targets_fd is None or targets_st is None:
        _record_dir_error(blockers, err)
        return

    stack: list[tuple[int, os.stat_result, Path, int]] = [(targets_fd, targets_st, ccbd_path / 'targets', 0)]
    visited_dirs = 0
    try:
        while stack:
            cur_fd, cur_st, cur_path, depth = stack.pop()
            try:
                names, truncated, list_err = process_roots._list_dir_bounded(
                    cur_fd,
                    cur_path,
                    cur_st,
                    max_entries=MAX_TARGETS,
                )
                if list_err is not None:
                    _record_dir_error(blockers, list_err)
                    continue
                if truncated:
                    _record(blockers, 'incomplete_evidence')

                for name in names:
                    kind = process_roots._lstat_entry_kind(cur_fd, name)
                    if kind == 'missing':
                        continue
                    if kind == 'symlink':
                        _record(blockers, 'metadata_symlink')
                        continue
                    if kind == 'permission':
                        _record(blockers, 'permission_denied')
                        continue
                    if kind == 'unreadable':
                        _record(blockers, 'incomplete_evidence')
                        continue
                    if kind == 'dir':
                        if depth >= MAX_TARGET_DEPTH or visited_dirs >= MAX_TARGETS:
                            _record(blockers, 'incomplete_evidence')
                            continue
                        child_fd, child_st, child_err = process_roots._open_subdir_nofollow(
                            cur_fd,
                            cur_st.st_dev,
                            name,
                        )
                        if child_err == 'missing':
                            continue
                        if child_err is not None or child_fd is None or child_st is None:
                            _record_dir_error(blockers, child_err)
                            continue
                        visited_dirs += 1
                        stack.append((child_fd, child_st, cur_path / name, depth + 1))
                    elif name == 'jobs.jsonl':
                        _check_jobs_ledger(cur_fd, cur_st.st_dev, project_id, blockers)
            finally:
                os.close(cur_fd)
    finally:
        while stack:
            leftover_fd, _, _, _ = stack.pop()
            os.close(leftover_fd)


def _check_agents_state(
    runtime_fd: int,
    runtime_st: os.stat_result,
    validated: _ValidatedScope,
    source: ProcessSource | None,
    blockers: dict[str, int],
) -> None:
    agents_fd, agents_st, err = process_roots._open_subdir_nofollow(runtime_fd, runtime_st.st_dev, 'agents')
    if err == 'missing':
        return
    if err is not None or agents_fd is None or agents_st is None:
        _record_dir_error(blockers, err)
        return

    try:
        names, truncated, list_err = process_roots._list_dir_bounded(
            agents_fd,
            validated.runtime_root / 'agents',
            agents_st,
            max_entries=MAX_AGENTS,
        )
        if list_err is not None:
            _record_dir_error(blockers, list_err)
            return
        if truncated:
            _record(blockers, 'incomplete_evidence')

        for entry_name in names:
            kind = process_roots._lstat_entry_kind(agents_fd, entry_name)
            if kind == 'missing':
                continue
            if kind == 'symlink':
                _record(blockers, 'metadata_symlink')
                continue
            if kind == 'permission':
                _record(blockers, 'permission_denied')
                continue
            if kind == 'unreadable':
                _record(blockers, 'incomplete_evidence')
                continue
            if kind != 'dir':
                continue
            if not process_roots._is_safe_agent_dir_name(entry_name):
                _record(blockers, 'agent_state_corrupt')
                continue

            agent_fd, agent_st, open_err = process_roots._open_subdir_nofollow(
                agents_fd,
                agents_st.st_dev,
                entry_name,
            )
            if open_err == 'missing':
                continue
            if open_err is not None or agent_fd is None or agent_st is None:
                _record_dir_error(blockers, open_err)
                continue
            try:
                _check_agent_runtime(agent_fd, agent_st.st_dev, entry_name, validated, source, blockers)
                _check_agent_hibernation(agent_fd, blockers)
                _check_agent_residency_guard(
                    agent_fd,
                    agent_st.st_dev,
                    validated.runtime_root / 'agents' / entry_name,
                    blockers,
                )
                _check_agent_helper(agent_fd, agent_st.st_dev, entry_name, source, blockers)
                _check_codex_helper_pids(agent_fd, agent_st.st_dev, source, blockers)
                _check_jobs_ledger(agent_fd, agent_st.st_dev, validated.project_id, blockers)
            finally:
                os.close(agent_fd)
    finally:
        os.close(agents_fd)


def _check_agent_runtime(
    agent_fd: int,
    agent_dev: int,
    agent_name: str,
    validated: _ValidatedScope,
    source: ProcessSource | None,
    blockers: dict[str, int],
) -> None:
    payload, mtime, err = process_roots._read_json_nofollow(agent_fd, agent_dev, 'runtime.json')
    if err == 'missing':
        return
    if err is not None or payload is None or mtime is None:
        _record_file_error(blockers, err, corrupt_code='agent_state_corrupt')
        return

    if (
        not process_roots._valid_schema_version(payload.get('schema_version'), _AGENT_RUNTIME_SCHEMA_VERSIONS)
        or payload.get('record_type') != 'agent_runtime'
    ):
        _record(blockers, 'agent_state_corrupt')
        return
    if not process_roots._matches_project_id(payload.get('project_id'), validated.project_id):
        _record(blockers, 'metadata_project_mismatch')
        return
    if process_roots._normalize_agent_field(payload.get('agent_name')) != agent_name:
        _record(blockers, 'agent_state_corrupt')
        return
    managed_by = payload.get('managed_by')
    if managed_by is not None and (not isinstance(managed_by, str) or managed_by.strip() != 'ccbd'):
        _record(blockers, 'agent_state_corrupt')
        return

    corrupt = False
    active = False

    raw_state = payload.get('state')
    if not isinstance(raw_state, str):
        corrupt = True
    else:
        state = raw_state.strip().lower()
        if state in _ACTIVE_AGENT_STATES:
            active = True
        elif state not in _INACTIVE_AGENT_STATES:
            corrupt = True

    for field_name, allowed in (
        ('desired_state', _STOPPED_DESIRED_STATES),
        ('pane_state', _STOPPED_PANE_STATES),
        ('lifecycle_state', _STOPPED_AGENT_LIFECYCLE_STATES),
    ):
        raw_val = payload.get(field_name)
        if raw_val is None:
            continue
        if not isinstance(raw_val, str):
            corrupt = True
        elif raw_val.strip().lower() not in allowed:
            active = True

    if 'queue_depth' in payload and payload.get('queue_depth') is not None:
        queue_depth = payload.get('queue_depth')
        if isinstance(queue_depth, bool) or not isinstance(queue_depth, int) or queue_depth < 0:
            corrupt = True
        elif queue_depth > 0:
            _record(blockers, 'pending_queue_items')

    runtime_pid, runtime_pid_ok = process_roots._parse_pid(payload.get('runtime_pid'), required=False)
    legacy_pid, legacy_pid_ok = process_roots._parse_pid(payload.get('pid'), required=False)
    if not runtime_pid_ok or not legacy_pid_ok:
        corrupt = True
    elif not active and _any_pid_active((runtime_pid, legacy_pid), recorded_mtime=mtime, process_source=source):
        active = True

    if active:
        _record(blockers, 'agent_active')
    if corrupt:
        _record(blockers, 'agent_state_corrupt')


def _check_agent_hibernation(agent_fd: int, blockers: dict[str, int]) -> None:
    status = _lstat_entry_status(agent_fd, 'hibernation.json')
    if status == 'missing':
        return
    if status == 'symlink':
        _record(blockers, 'metadata_symlink')
    elif status == 'permission':
        _record(blockers, 'permission_denied')
    elif status == 'unreadable':
        _record(blockers, 'incomplete_evidence')
    else:
        _record(blockers, 'agent_active')


def _check_agent_residency_guard(
    agent_fd: int,
    agent_dev: int,
    agent_path: Path,
    blockers: dict[str, int],
) -> None:
    """A worker's guard that still binds a native session blocks like a hibernation record.

    The residency supervisor persists ``provider-state/<provider>/residency-guard.json``
    independently of ``hibernation.json`` and nothing removes it, so a guard that binds a
    session, or that cannot be read, names history a later launch restores.
    """
    state_fd, state_st, err = process_roots._open_subdir_nofollow(agent_fd, agent_dev, 'provider-state')
    if err == 'missing':
        return
    if err is not None or state_fd is None or state_st is None:
        _record_dir_error(blockers, err)
        return

    try:
        names, truncated, list_err = process_roots._list_dir_bounded(
            state_fd,
            agent_path / 'provider-state',
            state_st,
            max_entries=_MAX_PROVIDER_STATE_ENTRIES,
        )
        if list_err is not None:
            _record_dir_error(blockers, list_err)
            return
        if truncated:
            _record(blockers, 'incomplete_evidence')

        for name in names:
            kind = process_roots._lstat_entry_kind(state_fd, name)
            if kind == 'missing':
                continue
            if kind == 'symlink':
                _record(blockers, 'metadata_symlink')
                continue
            if kind == 'permission':
                _record(blockers, 'permission_denied')
                continue
            if kind == 'unreadable':
                _record(blockers, 'incomplete_evidence')
                continue
            if kind != 'dir':
                continue

            provider_fd, provider_st, open_err = process_roots._open_subdir_nofollow(
                state_fd,
                state_st.st_dev,
                name,
            )
            if open_err == 'missing':
                continue
            if open_err is not None or provider_fd is None or provider_st is None:
                _record_dir_error(blockers, open_err)
                continue
            try:
                payload, _mtime, read_err = process_roots._read_json_nofollow(
                    provider_fd,
                    provider_st.st_dev,
                    _RESIDENCY_GUARD_FILENAME,
                )
            finally:
                os.close(provider_fd)
            if read_err == 'missing':
                continue
            if read_err is not None or payload is None:
                _record_file_error(blockers, read_err, corrupt_code='agent_state_corrupt')
            elif payload.get('session_id') is not None or payload.get('checkpoint') is not None:
                _record(blockers, 'agent_active')
    finally:
        os.close(state_fd)


def _check_agent_helper(
    agent_fd: int,
    agent_dev: int,
    agent_name: str,
    source: ProcessSource | None,
    blockers: dict[str, int],
) -> None:
    payload, mtime, err = process_roots._read_json_nofollow(agent_fd, agent_dev, 'helper.json')
    if err == 'missing':
        return
    if err is not None or payload is None or mtime is None:
        _record_file_error(blockers, err, corrupt_code='agent_state_corrupt')
        return

    if (
        not process_roots._valid_schema_version(payload.get('schema_version'), _SCHEMA_V1)
        or payload.get('record_type') != 'provider_helper_manifest'
        or process_roots._normalize_agent_field(payload.get('agent_name')) != agent_name
    ):
        _record(blockers, 'agent_state_corrupt')
        return

    state = payload.get('state')
    if state == 'running':
        _record(blockers, 'agent_active')
        return
    if state != 'stopped':
        _record(blockers, 'agent_state_corrupt')
        return

    leader_pid, pid_ok = process_roots._parse_pid(payload.get('leader_pid'), required=False)
    if not pid_ok:
        _record(blockers, 'agent_state_corrupt')
    elif leader_pid is not None and _is_pid_active(leader_pid, recorded_mtime=mtime, process_source=source):
        _record(blockers, 'agent_active')


def _check_codex_helper_pids(
    agent_fd: int,
    agent_dev: int,
    source: ProcessSource | None,
    blockers: dict[str, int],
) -> None:
    pr_fd, pr_st, pr_err = process_roots._open_subdir_nofollow(agent_fd, agent_dev, 'provider-runtime')
    if pr_err == 'missing':
        return
    if pr_err is not None or pr_fd is None or pr_st is None:
        _record_dir_error(blockers, pr_err)
        return

    try:
        codex_fd, codex_st, codex_err = process_roots._open_subdir_nofollow(pr_fd, pr_st.st_dev, 'codex')
    finally:
        os.close(pr_fd)

    if codex_err == 'missing':
        return
    if codex_err is not None or codex_fd is None or codex_st is None:
        _record_dir_error(blockers, codex_err)
        return

    try:
        for filename in _CODEX_PID_FILES:
            raw, mtime, err = process_roots._read_file_nofollow(
                codex_fd,
                codex_st.st_dev,
                filename,
                max_bytes=process_roots.MAX_PID_FILE_BYTES,
            )
            if err == 'missing':
                continue
            if err is not None or raw is None or mtime is None:
                _record_file_error(blockers, err, corrupt_code='agent_state_corrupt')
                continue
            pid = process_roots._parse_pid_file_bytes(raw)
            if pid is None:
                _record(blockers, 'agent_state_corrupt')
            elif _is_pid_active(pid, recorded_mtime=mtime, process_source=source):
                _record(blockers, 'agent_active')
    finally:
        os.close(codex_fd)


def _check_jobs_ledger(dir_fd: int, dir_dev: int, project_id: str, blockers: dict[str, int]) -> None:
    _check_jsonl_ledger(
        dir_fd,
        dir_dev,
        'jobs.jsonl',
        job_project_id=project_id,
        id_field='job_id',
        status_field='status',
        terminal_statuses=_TERMINAL_JOB_STATUSES,
        non_terminal_statuses=_PENDING_JOB_STATUSES,
        non_terminal_code='pending_jobs_exist',
        blockers=blockers,
    )


def _check_jsonl_ledger(
    dir_fd: int,
    dir_dev: int,
    filename: str,
    *,
    id_field: str,
    status_field: str,
    terminal_statuses: frozenset[str],
    non_terminal_statuses: frozenset[str],
    non_terminal_code: str,
    delivery_statuses: frozenset[str] = frozenset(),
    delivery_event_type_field: str | None = None,
    delivery_event_types: frozenset[str] = frozenset(),
    job_project_id: str | None = None,
    blockers: dict[str, int],
) -> None:
    if not process_roots._is_single_segment(filename):
        _record(blockers, 'ledger_corrupt')
        return
    try:
        before = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    except PermissionError:
        _record(blockers, 'permission_denied')
        return
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            _record(blockers, 'metadata_symlink')
        elif exc.errno in (errno.EACCES, errno.EPERM):
            _record(blockers, 'permission_denied')
        else:
            _record(blockers, 'incomplete_evidence')
        return

    if stat.S_ISLNK(before.st_mode):
        _record(blockers, 'metadata_symlink')
        return
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        _record(blockers, 'ledger_corrupt')
        return

    try:
        fd = os.open(filename, process_roots._FILE_OPEN_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return
    except PermissionError:
        _record(blockers, 'permission_denied')
        return
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            _record(blockers, 'metadata_symlink')
        elif exc.errno == errno.EISDIR:
            _record(blockers, 'ledger_corrupt')
        elif exc.errno in (errno.EACCES, errno.EPERM):
            _record(blockers, 'permission_denied')
        else:
            _record(blockers, 'incomplete_evidence')
        return

    try:
        handle = os.fdopen(fd, 'rb')
    except Exception:
        os.close(fd)
        _record(blockers, 'incomplete_evidence')
        return

    latest: dict[str, tuple[str, str | None]] = {}
    corrupt = False
    incomplete = False
    bytes_read = 0
    line_count = 0

    try:
        with handle:
            fst = os.fstat(handle.fileno())
            if not os.path.samestat(before, fst) or fst.st_nlink != 1:
                _record(blockers, 'ledger_corrupt')
                return
            if fst.st_dev != dir_dev or fst.st_size > MAX_LEDGER_BYTES:
                _record(blockers, 'incomplete_evidence')
                return

            while True:
                raw_line = handle.readline(MAX_LEDGER_LINE_BYTES + 1)
                if not raw_line:
                    break
                bytes_read += len(raw_line)
                if len(raw_line) > MAX_LEDGER_LINE_BYTES or bytes_read > MAX_LEDGER_BYTES:
                    incomplete = True
                    break
                line_count += 1
                if line_count > MAX_LEDGER_LINES:
                    incomplete = True
                    break

                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped.decode('utf-8'))
                except (UnicodeDecodeError, ValueError, RecursionError):
                    corrupt = True
                    continue
                if not isinstance(record, dict):
                    corrupt = True
                    continue

                raw_id = record.get(id_field)
                raw_status = record.get(status_field)
                if not isinstance(raw_id, str) or not raw_id.strip() or not isinstance(raw_status, str):
                    corrupt = True
                    continue
                status = raw_status.strip().lower()
                if status not in terminal_statuses and status not in non_terminal_statuses and status not in delivery_statuses:
                    corrupt = True
                    continue
                if job_project_id is not None:
                    if 'project_id' in record and record['project_id'] != job_project_id:
                        _record(blockers, 'metadata_project_mismatch')
                        continue
                    if 'record_type' in record and (
                        record['record_type'] != 'job_record'
                        or (status in terminal_statuses and not isinstance(record.get('terminal_decision'), dict))
                    ):
                        corrupt = True
                        continue
                if raw_id != raw_id.strip():
                    corrupt = True
                    continue

                event_type: str | None = None
                if delivery_event_type_field is not None:
                    raw_event_type = record.get(delivery_event_type_field)
                    if isinstance(raw_event_type, str):
                        event_type = raw_event_type.strip().lower()

                item_id = raw_id
                if item_id not in latest and len(latest) >= MAX_TRACKED_IDS:
                    incomplete = True
                    break
                latest[item_id] = (status, event_type)

            after = os.fstat(handle.fileno())
            if after.st_ctime_ns != fst.st_ctime_ns or after.st_size != fst.st_size:
                incomplete = True
    except PermissionError:
        _record(blockers, 'permission_denied')
        return
    except OSError:
        _record(blockers, 'incomplete_evidence')
        return

    for status, event_type in latest.values():
        if status in terminal_statuses:
            continue
        if status in delivery_statuses or (
            status in non_terminal_statuses and event_type is not None and event_type in delivery_event_types
        ):
            _record(blockers, 'pending_delivery')
        elif status in non_terminal_statuses:
            _record(blockers, non_terminal_code)

    if corrupt:
        _record(blockers, 'ledger_corrupt')
    if incomplete:
        _record(blockers, 'incomplete_evidence')


def _validate_socket_path_field(raw_value: object, blockers: dict[str, int]) -> None:
    if raw_value is None:
        return
    if not isinstance(raw_value, str) or '\x00' in raw_value:
        _record(blockers, 'ledger_corrupt')


def _check_external_sockets(
    ccb_fd: int,
    ccb_st: os.stat_result,
    validated: _ValidatedScope,
    blockers: dict[str, int],
) -> None:
    if validated.relocated:
        anchor_ccbd_fd, _anchor_ccbd_st, err = process_roots._open_subdir_nofollow(ccb_fd, ccb_st.st_dev, 'ccbd')
        if err not in (None, 'missing'):
            _record_dir_error(blockers, err)
        elif anchor_ccbd_fd is not None:
            try:
                for sock_name in _CCBD_SOCKET_FILES:
                    _check_socket_entry(anchor_ccbd_fd, sock_name, blockers)
            finally:
                os.close(anchor_ccbd_fd)

    socket_key = validated.project_id[:12]
    fallback_names = (f'ccbd-{socket_key}.sock', f'tmux-{socket_key}.sock')

    candidates: list[tuple[Path, bool]] = []
    seen_norm: set[str] = set()

    def _add_dir(path: Path, *, shared_tmp: bool) -> None:
        norm = process_roots._lexical_norm(path)
        if norm not in seen_norm:
            seen_norm.add(norm)
            candidates.append((path, shared_tmp))

    for env_name in ('XDG_RUNTIME_DIR', 'TMPDIR'):
        base = process_roots._parse_env_abs_path(os.environ.get(env_name, ''))
        if base is not None:
            _add_dir(base / 'ccb-runtime', shared_tmp=False)
    _add_dir(Path('/tmp/ccb-runtime'), shared_tmp=True)

    seen_dir_ids: set[tuple[int, int]] = set()
    euid = os.geteuid() if hasattr(os, 'geteuid') else None
    for sock_dir, shared_tmp in candidates:
        try:
            st = os.lstat(sock_dir)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except PermissionError:
            if not shared_tmp:
                _record(blockers, 'permission_denied')
            continue
        except OSError:
            if not shared_tmp:
                _record(blockers, 'incomplete_evidence')
            continue

        if stat.S_ISLNK(st.st_mode):
            _record(blockers, 'metadata_symlink')
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue

        other_user_shared_tmp = shared_tmp and euid is not None and st.st_uid != euid
        try:
            dir_fd = os.open(sock_dir, process_roots._DIR_OPEN_FLAGS)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except PermissionError:
            if not other_user_shared_tmp:
                _record(blockers, 'permission_denied')
            continue
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                _record(blockers, 'metadata_symlink')
            elif not other_user_shared_tmp:
                _record(blockers, 'incomplete_evidence')
            continue

        try:
            fst = os.fstat(dir_fd)
            dir_id = (fst.st_dev, fst.st_ino)
            if dir_id in seen_dir_ids:
                continue
            seen_dir_ids.add(dir_id)
            for name in fallback_names:
                _check_socket_entry(dir_fd, name, blockers)
        finally:
            os.close(dir_fd)


def _check_socket_entry(dir_fd: int, name: str, blockers: dict[str, int]) -> None:
    status = _lstat_entry_status(dir_fd, name)
    if status == 'missing':
        return
    if status == 'symlink':
        _record(blockers, 'metadata_symlink')
    elif status == 'permission':
        _record(blockers, 'permission_denied')
    elif status == 'unreadable':
        _record(blockers, 'incomplete_evidence')
    else:
        _record(blockers, 'daemon_socket_present')


def _lstat_entry_status(dir_fd: int, name: str) -> str:
    if not process_roots._is_single_segment(name):
        return 'unreadable'
    try:
        st = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return 'missing'
    except PermissionError:
        return 'permission'
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return 'symlink'
        if exc.errno in (errno.EACCES, errno.EPERM):
            return 'permission'
        return 'unreadable'
    return 'symlink' if stat.S_ISLNK(st.st_mode) else 'present'


def _any_pid_active(
    pids: tuple[int | None, ...],
    *,
    recorded_mtime: float,
    process_source: ProcessSource | None,
) -> bool:
    seen: set[int] = set()
    for pid in pids:
        if pid is None or pid in seen:
            continue
        seen.add(pid)
        if _is_pid_active(pid, recorded_mtime=recorded_mtime, process_source=process_source):
            return True
    return False


def _is_pid_active(
    pid: int,
    *,
    recorded_mtime: float,
    process_source: ProcessSource | None,
) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or pid > process_roots._MAX_PID:
        return True
    if process_source is not None:
        try:
            info = process_source.info(pid)
        except (FileNotFoundError, ProcessLookupError):
            return False
        except PermissionError:
            return True
        except OSError as exc:
            return exc.errno not in (errno.ENOENT, errno.ESRCH)
        except Exception:
            return True
        if not math.isfinite(recorded_mtime) or not math.isfinite(info.started_at):
            return True
        return info.started_at <= recorded_mtime + _PID_REUSE_GRACE_SECONDS
    return _kill_zero_same_user_alive(pid)


def _kill_zero_same_user_alive(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or pid > process_roots._MAX_PID:
        return True
    if os.name == 'nt':
        from process_liveness import process_exists

        try:
            return bool(process_exists(pid))
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH
    except Exception:
        return True
    return True


__all__ = [
    'BLOCKER_REASON_CODES',
    'MAX_AGENTS',
    'MAX_EXECUTIONS',
    'MAX_LEASES',
    'MAX_LEDGER_BYTES',
    'MAX_LEDGER_LINE_BYTES',
    'MAX_LEDGER_LINES',
    'MAX_MAILBOXES',
    'MAX_TARGET_DEPTH',
    'MAX_TARGETS',
    'MAX_TRACKED_IDS',
    'cleanup_blockers',
]
