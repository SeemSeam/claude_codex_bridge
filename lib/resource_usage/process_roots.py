"""Read-only, bounded, no-symlink discovery of candidate project process roots.

This module reads only existing runtime metadata for a trusted
``ResourceProject`` and returns candidate ``Root`` records. It never executes
subprocesses, probes sockets or PIDs, sweeps ``/proc``, writes files, or reads
credentials or session transcripts.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
import errno
import json
import math
import os
from pathlib import Path
import re
import stat
from typing import Any, TYPE_CHECKING

from agents.models_runtime.names import RESERVED_AGENT_NAMES
from provider_core.registry_runtime.builtin_backends import (
    CORE_PROVIDER_NAMES,
    OPTIONAL_PROVIDER_NAMES,
)

if TYPE_CHECKING:
    from .discovery import ResourceProject


MAX_METADATA_BYTES = 256 * 1024
MAX_PID_FILE_BYTES = 4096
MAX_AGENTS = 1024
# A host registry covers many projects. Keep individual runtime/service files
# on the smaller per-record limit even when the registry grows.
MAX_MOBILE_PROJECTS = 8192
MAX_MOBILE_REGISTRY_BYTES = 4 * 1024 * 1024
MAX_ROOTS = 4096

_MAX_PID = (1 << 31) - 1
_PROJECT_ID_RE = re.compile(r'^[0-9a-f]{64}$')
_AGENT_DIR_RE = re.compile(r'^[a-z][a-z0-9_-]{0,31}$')
_AGENT_NAME_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9_-]{0,31}$')
_PID_TEXT_RE = re.compile(r'^[1-9][0-9]{0,9}$')

_PROVIDERS = frozenset(CORE_PROVIDER_NAMES + OPTIONAL_PROVIDER_NAMES)
_ACTIVE_AGENT_STATES = frozenset({'starting', 'idle', 'busy', 'degraded', 'stopping'})
_INACTIVE_AGENT_STATES = frozenset({'stopped', 'failed'})
_ACTIVE_LIFECYCLE_PHASES = frozenset({'starting', 'mounted', 'stopping'})
_INACTIVE_LIFECYCLE_PHASES = frozenset({'unmounted', 'failed'})
_CCBD_SCHEMA_VERSIONS = frozenset({1, 2})
_AGENT_RUNTIME_SCHEMA_VERSIONS = frozenset({1, 2})
_HELPER_KIND_PROVIDERS: dict[str, str] = {
    'codex_bridge': 'codex',
}
# stop_flow removes app-server.pid and helper.json on clean shutdown, but leaves
# bridge.pid and codex.pid behind; skip those two when runtime.json is stopped/failed.
_CODEX_STOP_RESIDUAL_PID_FILES = frozenset({'bridge.pid', 'codex.pid'})

_BAD_IDENTITY_STATUSES = frozenset({'symlink', 'corrupt', 'relocated', 'conflict'})
_VALID_RUNTIME_STATUSES = frozenset({'in_project', 'ok'})

_DIR_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, 'O_DIRECTORY', 0)
    | getattr(os, 'O_NOFOLLOW', 0)
    | getattr(os, 'O_CLOEXEC', 0)
)
_FILE_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, 'O_NOFOLLOW', 0)
    | getattr(os, 'O_CLOEXEC', 0)
    | getattr(os, 'O_NONBLOCK', 0)
)
_SUPPORTS_FD_SCANDIR = os.scandir in os.supports_fd
_SUPPORTS_DIR_FD = os.open in os.supports_dir_fd and hasattr(os, 'O_NOFOLLOW') and hasattr(os, 'O_DIRECTORY')


@dataclass(frozen=True)
class Root:
    pid: int
    role: str
    recorded_at: float
    agent: str | None = None
    provider: str | None = None
    dispatch: tuple[str, float | None] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class _ValidatedProject:
    project_id: str
    project_root: Path
    ccb_dir: Path
    runtime_root: Path


@dataclass(frozen=True)
class _AgentRuntimeOutcome:
    status: str  # 'missing' | 'active' | 'inactive' | 'foreign' | 'invalid'
    provider: str | None = None


class _Collector:
    def __init__(self, errors: dict[str, int]) -> None:
        self.errors = errors
        self._by_key: dict[tuple[int, str, str | None, str | None], float] = {}
        self.dispatch: dict[str, tuple[str, float | None]] = {}
        self._limit_hit = False

    def error(self, reason: str) -> None:
        self.errors[reason] = self.errors.get(reason, 0) + 1

    def add(
        self,
        pid: int,
        role: str,
        recorded_at: float,
        *,
        agent: str | None = None,
        provider: str | None = None,
    ) -> None:
        key = (pid, role, agent, provider)
        existing = self._by_key.get(key)
        if existing is not None:
            if recorded_at < existing:
                self._by_key[key] = recorded_at
            return
        if len(self._by_key) >= MAX_ROOTS:
            if not self._limit_hit:
                self._limit_hit = True
                self.error('metadata_limit')
            return
        self._by_key[key] = recorded_at

    def roots(self) -> list[Root]:
        return [
            Root(
                pid=pid,
                role=role,
                recorded_at=recorded_at,
                agent=agent,
                provider=provider,
                dispatch=self.dispatch.get(agent) if role == 'provider' else None,
            )
            for (pid, role, agent, provider), recorded_at in self._by_key.items()
        ]


class MobileRegistry:
    """One scan's registry snapshot. Never cache credentials or service PIDs."""

    def __init__(self) -> None:
        self._directory: tuple[int, int] | None = None
        self._entries: dict[str, list[Mapping]] = {}
        self._error: str | None = None

    def bindings(
        self, fd: int, st: os.stat_result, project_id: str, collector: _Collector,
    ) -> list[Mapping] | None:
        directory = (st.st_dev, st.st_ino)
        if self._directory != directory:
            self._directory = directory
            self._entries.clear()
            self._error = self._load(fd, st.st_dev)
        if self._error:
            collector.error(self._error)
            return None
        return self._entries.get(project_id)

    def _load(self, fd: int, device: int) -> str | None:
        payload, _, err = _read_json_nofollow(
            fd, device, 'projects.json', max_bytes=MAX_MOBILE_REGISTRY_BYTES,
        )
        if err == 'missing':
            return None
        if err or payload is None:
            return _mobile_file_error(err)
        entries = payload.get('projects')
        if (not _valid_schema_version(payload.get('schema_version'), frozenset({1}))
                or payload.get('record_type') != 'ccb_mobile_host_project_registry'
                or not isinstance(entries, list)):
            return 'mobile_host_invalid'
        if len(entries) > MAX_MOBILE_PROJECTS:
            return 'metadata_limit'
        for entry in entries:
            if not isinstance(entry, Mapping):
                return 'mobile_host_invalid'
            key = entry.get('project_id')
            if isinstance(key, str) and _PROJECT_ID_RE.fullmatch(key):
                # A later conflicting binding must not override earlier evidence.
                self._entries.setdefault(key, []).append({
                    'project_root': entry.get('project_root'),
                    'ccbd_socket_path': entry.get('ccbd_socket_path'),
                })
        return None


def collect_roots(
    project: ResourceProject, errors: dict[str, int], *, registry: MobileRegistry | None = None,
) -> list[Root]:
    """Collect candidate process roots strictly read-only from trusted project metadata."""
    collector = _Collector(errors)
    if not _SUPPORTS_DIR_FD:
        collector.error('platform_unsupported')
        return []

    validated = _validate_project(project, collector)
    if validated is None:
        return []

    root_fd, root_st, root_err = _open_dir_nofollow(validated.runtime_root)
    if root_err is not None or root_fd is None or root_st is None:
        if root_err == 'missing':
            collector.error('runtime_root_missing')
        elif root_err == 'symlink':
            collector.error('runtime_root_symlink')
        elif root_err == 'permission':
            collector.error('permission_denied')
        else:
            collector.error('runtime_root_invalid')
        return []

    try:
        _collect_ccbd_roots(root_fd, root_st.st_dev, validated, collector)
        _collect_agent_roots(root_fd, root_st.st_dev, validated, collector)
    finally:
        os.close(root_fd)

    _collect_mobile_host_root(validated, collector, registry)
    return collector.roots()


def _validate_project(project: object, collector: _Collector) -> _ValidatedProject | None:
    if getattr(project, 'trusted', False) is not True:
        collector.error('project_untrusted')
        return None

    project_id = getattr(project, 'project_id', None)
    if not isinstance(project_id, str) or _PROJECT_ID_RE.fullmatch(project_id) is None:
        collector.error('project_id_invalid')
        return None

    identity_status = getattr(project, 'identity_status', None)
    if identity_status is not None and (
        not isinstance(identity_status, str) or identity_status in _BAD_IDENTITY_STATUSES
    ):
        collector.error('project_untrusted')
        return None

    runtime_status = getattr(project, 'runtime_status', 'in_project')
    if runtime_status is not None and (
        not isinstance(runtime_status, str) or runtime_status not in _VALID_RUNTIME_STATUSES
    ):
        collector.error('project_untrusted')
        return None

    project_root = _parse_abs_path(getattr(project, 'project_root', None))
    ccb_dir = _parse_abs_path(getattr(project, 'ccb_dir', None))
    if project_root is None or ccb_dir is None:
        collector.error('project_untrusted')
        return None
    if _lexical_norm(ccb_dir) != _lexical_norm(project_root / '.ccb'):
        collector.error('project_untrusted')
        return None
    roots_runtime: Path | None = None
    raw_roots = getattr(project, 'roots', ())
    if raw_roots is not None:
        if not isinstance(raw_roots, (tuple, list)):
            collector.error('project_untrusted')
            return None
        for item in raw_roots:
            try:
                kind, raw_path = item
            except (TypeError, ValueError):
                collector.error('project_untrusted')
                return None
            if not isinstance(kind, str) or not kind.strip():
                collector.error('project_untrusted')
                return None
            parsed = _parse_abs_path(raw_path)
            if parsed is None:
                collector.error('project_untrusted')
                return None
            if kind == 'runtime':
                if roots_runtime is not None and _lexical_norm(roots_runtime) != _lexical_norm(parsed):
                    collector.error('project_untrusted')
                    return None
                roots_runtime = parsed

    explicit_runtime = getattr(project, 'runtime_root', None)
    if explicit_runtime is not None:
        parsed_runtime = _parse_abs_path(explicit_runtime)
        if parsed_runtime is None:
            collector.error('project_untrusted')
            return None
        if roots_runtime is not None and _lexical_norm(roots_runtime) != _lexical_norm(parsed_runtime):
            collector.error('project_untrusted')
            return None
        runtime_root = parsed_runtime
    elif roots_runtime is not None:
        runtime_root = roots_runtime
    else:
        runtime_root = ccb_dir

    return _ValidatedProject(
        project_id=project_id,
        project_root=project_root,
        ccb_dir=ccb_dir,
        runtime_root=runtime_root,
    )


def _collect_ccbd_roots(
    root_fd: int,
    root_dev: int,
    project: _ValidatedProject,
    collector: _Collector,
) -> None:
    ccbd_fd, ccbd_st, err = _open_subdir_nofollow(root_fd, root_dev, 'ccbd')
    if err == 'missing':
        return
    if err is not None or ccbd_fd is None or ccbd_st is None:
        _record_file_error(collector, err, invalid_code='ccbd_metadata_invalid')
        return

    try:
        _collect_lease_roots(ccbd_fd, ccbd_st.st_dev, project, collector)
        _collect_keeper_roots(ccbd_fd, ccbd_st.st_dev, project, collector)
        _collect_lifecycle_roots(ccbd_fd, ccbd_st.st_dev, project, collector)
    finally:
        os.close(ccbd_fd)


def _collect_lease_roots(
    ccbd_fd: int,
    ccbd_dev: int,
    project: _ValidatedProject,
    collector: _Collector,
) -> None:
    payload, mtime, err = _read_json_nofollow(ccbd_fd, ccbd_dev, 'lease.json')
    if err == 'missing':
        return
    if err is not None or payload is None or mtime is None:
        _record_file_error(collector, err, invalid_code='ccbd_metadata_invalid')
        return

    if not _valid_schema_version(payload.get('schema_version'), _CCBD_SCHEMA_VERSIONS):
        collector.error('ccbd_metadata_invalid')
        return
    if payload.get('record_type') != 'ccbd_lease':
        collector.error('ccbd_metadata_invalid')
        return
    if not _matches_project_id(payload.get('project_id'), project.project_id):
        collector.error('metadata_project_mismatch')
        return

    mount_state = payload.get('mount_state')
    if mount_state == 'unmounted':
        return
    if mount_state != 'mounted':
        collector.error('ccbd_metadata_invalid')
        return

    started_at, started_ok = _parse_optional_timestamp(payload.get('started_at'))
    heartbeat_at, heartbeat_ok = _parse_optional_timestamp(payload.get('last_heartbeat_at'))
    if not started_ok or not heartbeat_ok:
        collector.error('ccbd_metadata_invalid')
        return

    ccbd_pid, ccbd_ok = _parse_pid(payload.get('ccbd_pid'), required=True)
    keeper_pid, keeper_ok = _parse_pid(payload.get('keeper_pid'), required=False)
    if not ccbd_ok or not keeper_ok or ccbd_pid is None:
        collector.error('ccbd_metadata_invalid')
        return

    recorded_at = _upper_bound(mtime, started_at, heartbeat_at)
    collector.add(ccbd_pid, 'core', recorded_at)
    if keeper_pid is not None:
        # A replacement keeper can join after ccbd started.
        collector.add(keeper_pid, 'core', mtime)


def _collect_keeper_roots(
    ccbd_fd: int,
    ccbd_dev: int,
    project: _ValidatedProject,
    collector: _Collector,
) -> None:
    payload, mtime, err = _read_json_nofollow(ccbd_fd, ccbd_dev, 'keeper.json')
    if err == 'missing':
        return
    if err is not None or payload is None or mtime is None:
        _record_file_error(collector, err, invalid_code='ccbd_metadata_invalid')
        return

    if not _valid_schema_version(payload.get('schema_version'), _CCBD_SCHEMA_VERSIONS):
        collector.error('ccbd_metadata_invalid')
        return
    if payload.get('record_type') != 'ccbd_keeper':
        collector.error('ccbd_metadata_invalid')
        return
    if not _matches_project_id(payload.get('project_id'), project.project_id):
        collector.error('metadata_project_mismatch')
        return

    state = payload.get('state')
    if state == 'stopped':
        return
    if state != 'running':
        collector.error('ccbd_metadata_invalid')
        return

    started_at, started_ok = _parse_optional_timestamp(payload.get('started_at'))
    last_check_at, check_ok = _parse_optional_timestamp(payload.get('last_check_at'))
    if not started_ok or not check_ok:
        collector.error('ccbd_metadata_invalid')
        return

    keeper_pid, keeper_ok = _parse_pid(payload.get('keeper_pid'), required=True)
    if not keeper_ok or keeper_pid is None:
        collector.error('ccbd_metadata_invalid')
        return

    recorded_at = _upper_bound(mtime, started_at, last_check_at)
    collector.add(keeper_pid, 'core', recorded_at)


def _collect_lifecycle_roots(
    ccbd_fd: int,
    ccbd_dev: int,
    project: _ValidatedProject,
    collector: _Collector,
) -> None:
    payload, mtime, err = _read_json_nofollow(ccbd_fd, ccbd_dev, 'lifecycle.json')
    if err == 'missing':
        return
    if err is not None or payload is None or mtime is None:
        _record_file_error(collector, err, invalid_code='ccbd_metadata_invalid')
        return

    if not _valid_schema_version(payload.get('schema_version'), _CCBD_SCHEMA_VERSIONS):
        collector.error('ccbd_metadata_invalid')
        return
    if payload.get('record_type') != 'ccbd_lifecycle':
        collector.error('ccbd_metadata_invalid')
        return
    if not _matches_project_id(payload.get('project_id'), project.project_id):
        collector.error('metadata_project_mismatch')
        return

    desired_state = payload.get('desired_state')
    if desired_state is not None and desired_state not in ('running', 'stopped'):
        collector.error('ccbd_metadata_invalid')
        return

    phase = payload.get('phase')
    if not isinstance(phase, str):
        collector.error('ccbd_metadata_invalid')
        return
    if phase in _INACTIVE_LIFECYCLE_PHASES:
        return
    if phase not in _ACTIVE_LIFECYCLE_PHASES:
        collector.error('ccbd_metadata_invalid')
        return

    phase_started_at, phase_ok = _parse_optional_timestamp(payload.get('phase_started_at'))
    last_progress_at, progress_ok = _parse_optional_timestamp(payload.get('last_progress_at'))
    if not phase_ok or not progress_ok:
        collector.error('ccbd_metadata_invalid')
        return

    owner_pid, owner_ok = _parse_pid(payload.get('owner_pid'), required=False)
    keeper_pid, keeper_ok = _parse_pid(payload.get('keeper_pid'), required=False)
    if not owner_ok or not keeper_ok:
        collector.error('ccbd_metadata_invalid')
        return

    if owner_pid is not None:
        collector.add(owner_pid, 'core', _upper_bound(mtime, phase_started_at, last_progress_at))
    if keeper_pid is not None:
        # keeper adoption updates keeper_pid without modifying phase_started_at.
        collector.add(keeper_pid, 'core', mtime)


def _collect_agent_roots(
    root_fd: int,
    root_dev: int,
    project: _ValidatedProject,
    collector: _Collector,
) -> None:
    agents_fd, agents_st, err = _open_subdir_nofollow(root_fd, root_dev, 'agents')
    if err == 'missing':
        return
    if err is not None or agents_fd is None or agents_st is None:
        _record_file_error(collector, err, invalid_code='runtime_metadata_invalid')
        return

    try:
        names, truncated, list_err = _list_dir_bounded(
            agents_fd,
            project.runtime_root / 'agents',
            agents_st,
            max_entries=MAX_AGENTS,
        )
        if list_err is not None:
            _record_file_error(collector, list_err, invalid_code='runtime_metadata_invalid')
            return
        if truncated:
            collector.error('metadata_limit')

        for entry_name in names:
            entry_kind = _lstat_entry_kind(agents_fd, entry_name)
            if entry_kind == 'missing':
                continue
            if entry_kind == 'symlink':
                collector.error('metadata_symlink')
                continue
            if entry_kind == 'permission':
                collector.error('permission_denied')
                continue
            if entry_kind == 'unreadable':
                collector.error('metadata_unreadable')
                continue
            if entry_kind != 'dir':
                continue

            if not _is_safe_agent_dir_name(entry_name):
                collector.error('agent_name_invalid')
                continue

            _collect_one_agent(
                agents_fd,
                agents_st.st_dev,
                entry_name,
                project,
                collector,
            )
    finally:
        os.close(agents_fd)


def _collect_one_agent(
    agents_fd: int,
    agents_dev: int,
    agent_name: str,
    project: _ValidatedProject,
    collector: _Collector,
) -> None:
    agent_fd, agent_st, err = _open_subdir_nofollow(agents_fd, agents_dev, agent_name)
    if err == 'missing':
        return
    if err is not None or agent_fd is None or agent_st is None:
        _record_file_error(collector, err, invalid_code='runtime_metadata_invalid')
        return

    try:
        runtime_outcome = _collect_agent_runtime(
            agent_fd,
            agent_st.st_dev,
            agent_name,
            project,
            collector,
        )
        if runtime_outcome.status in ('foreign', 'invalid'):
            return

        _collect_agent_helper_manifest(
            agent_fd,
            agent_st.st_dev,
            agent_name,
            runtime_outcome,
            collector,
        )
        _collect_codex_helper_pids(
            agent_fd,
            agent_st.st_dev,
            agent_name,
            runtime_outcome,
            collector,
        )
    finally:
        os.close(agent_fd)


def _collect_agent_runtime(
    agent_fd: int,
    agent_dev: int,
    agent_name: str,
    project: _ValidatedProject,
    collector: _Collector,
) -> _AgentRuntimeOutcome:
    payload, mtime, err = _read_json_nofollow(agent_fd, agent_dev, 'runtime.json')
    if err == 'missing':
        return _AgentRuntimeOutcome('missing')
    if err is not None or payload is None or mtime is None:
        _record_file_error(collector, err, invalid_code='runtime_metadata_invalid')
        return _AgentRuntimeOutcome('invalid')

    if not _valid_schema_version(payload.get('schema_version'), _AGENT_RUNTIME_SCHEMA_VERSIONS):
        collector.error('runtime_metadata_invalid')
        return _AgentRuntimeOutcome('invalid')
    if payload.get('record_type') != 'agent_runtime':
        collector.error('runtime_metadata_invalid')
        return _AgentRuntimeOutcome('invalid')
    if not _matches_project_id(payload.get('project_id'), project.project_id):
        collector.error('metadata_project_mismatch')
        return _AgentRuntimeOutcome('foreign')

    recorded_agent = _normalize_agent_field(payload.get('agent_name'))
    if recorded_agent is None or recorded_agent != agent_name:
        collector.error('agent_name_invalid')
        return _AgentRuntimeOutcome('invalid')

    managed_by = payload.get('managed_by')
    if managed_by is not None and (not isinstance(managed_by, str) or managed_by.strip() != 'ccbd'):
        collector.error('runtime_metadata_invalid')
        return _AgentRuntimeOutcome('invalid')

    state = payload.get('state')
    if not isinstance(state, str):
        collector.error('runtime_metadata_invalid')
        return _AgentRuntimeOutcome('invalid')
    if state in _INACTIVE_AGENT_STATES:
        provider = _normalize_provider(payload.get('provider'))
        return _AgentRuntimeOutcome('inactive', provider=provider)
    if state not in _ACTIVE_AGENT_STATES:
        collector.error('runtime_metadata_invalid')
        return _AgentRuntimeOutcome('invalid')

    provider = _normalize_provider(payload.get('provider'))
    if provider is None:
        collector.error('provider_invalid')
        return _AgentRuntimeOutcome('invalid')

    started_at, started_ok = _parse_optional_timestamp(payload.get('started_at'))
    last_seen_at, seen_ok = _parse_optional_timestamp(payload.get('last_seen_at'))
    if not started_ok or not seen_ok:
        collector.error('runtime_metadata_invalid')
        return _AgentRuntimeOutcome('invalid')

    runtime_pid, runtime_pid_ok = _parse_pid(payload.get('runtime_pid'), required=False)
    legacy_pid, legacy_pid_ok = _parse_pid(payload.get('pid'), required=False)
    if not runtime_pid_ok or not legacy_pid_ok:
        collector.error('runtime_metadata_invalid')
        return _AgentRuntimeOutcome('invalid')

    effective_pid = runtime_pid if runtime_pid is not None else legacy_pid
    if effective_pid is not None:
        recorded_at = _upper_bound(mtime, started_at, last_seen_at)
        depth = payload.get('queue_depth')
        if state == 'busy':
            collector.dispatch[agent_name] = ('busy', None)
        elif type(depth) is int and depth > 0:
            collector.dispatch[agent_name] = ('queued', None)
        elif (state == 'idle' and type(depth) is int and depth == 0 and managed_by == 'ccbd'
              and payload.get('health') in ('healthy', 'restored') and payload.get('desired_state') == 'mounted'):
            since, _ = _parse_optional_timestamp(payload.get('dispatch_idle_since'))
            if since is not None and (since > mtime + 1 or (started_at is not None and since < started_at)):
                since = None
            collector.dispatch[agent_name] = ('idle', since)
        collector.add(
            effective_pid,
            'provider',
            recorded_at,
            agent=agent_name,
            provider=provider,
        )
    else:
        collector.error('runtime_pid_missing')
    return _AgentRuntimeOutcome('active', provider=provider)


def _collect_agent_helper_manifest(
    agent_fd: int,
    agent_dev: int,
    agent_name: str,
    runtime_outcome: _AgentRuntimeOutcome,
    collector: _Collector,
) -> None:
    payload, mtime, err = _read_json_nofollow(agent_fd, agent_dev, 'helper.json')
    if err == 'missing':
        return
    if err is not None or payload is None or mtime is None:
        _record_file_error(collector, err, invalid_code='helper_metadata_invalid')
        return

    if not _valid_schema_version(payload.get('schema_version'), frozenset({1})):
        collector.error('helper_metadata_invalid')
        return
    if payload.get('record_type') != 'provider_helper_manifest':
        collector.error('helper_metadata_invalid')
        return

    recorded_agent = _normalize_agent_field(payload.get('agent_name'))
    if recorded_agent is None or recorded_agent != agent_name:
        collector.error('agent_name_invalid')
        return

    helper_kind = payload.get('helper_kind')
    if not isinstance(helper_kind, str) or helper_kind not in _HELPER_KIND_PROVIDERS:
        collector.error('helper_metadata_invalid')
        return
    helper_provider = _HELPER_KIND_PROVIDERS[helper_kind]

    if runtime_outcome.status in {'active', 'inactive'} and runtime_outcome.provider not in (None, helper_provider):
        return

    state = payload.get('state')
    if state == 'stopped':
        return
    if state != 'running':
        collector.error('helper_metadata_invalid')
        return

    leader_pid, pid_ok = _parse_pid(payload.get('leader_pid'), required=True)
    if not pid_ok or leader_pid is None:
        collector.error('helper_metadata_invalid')
        return

    started_at, started_ok = _parse_optional_timestamp(payload.get('started_at'))
    if not started_ok:
        collector.error('helper_metadata_invalid')
        return

    collector.add(
        leader_pid,
        'helper',
        _upper_bound(mtime, started_at),
        agent=agent_name,
        provider=helper_provider,
    )


def _collect_codex_helper_pids(
    agent_fd: int,
    agent_dev: int,
    agent_name: str,
    runtime_outcome: _AgentRuntimeOutcome,
    collector: _Collector,
) -> None:
    if runtime_outcome.status == 'active' and runtime_outcome.provider != 'codex':
        return
    if runtime_outcome.status == 'inactive' and runtime_outcome.provider not in (None, 'codex'):
        return

    pr_fd, pr_st, pr_err = _open_subdir_nofollow(agent_fd, agent_dev, 'provider-runtime')
    if pr_err == 'missing':
        return
    if pr_err is not None or pr_fd is None or pr_st is None:
        _record_file_error(collector, pr_err, invalid_code='pid_file_invalid')
        return

    try:
        codex_fd, codex_st, codex_err = _open_subdir_nofollow(pr_fd, pr_st.st_dev, 'codex')
    finally:
        os.close(pr_fd)

    if codex_err == 'missing':
        return
    if codex_err is not None or codex_fd is None or codex_st is None:
        _record_file_error(collector, codex_err, invalid_code='pid_file_invalid')
        return

    try:
        for filename in ('bridge.pid', 'codex.pid', 'app-server.pid'):
            if runtime_outcome.status == 'inactive' and filename in _CODEX_STOP_RESIDUAL_PID_FILES:
                continue
            raw, mtime, err = _read_file_nofollow(
                codex_fd,
                codex_st.st_dev,
                filename,
                max_bytes=MAX_PID_FILE_BYTES,
            )
            if err == 'missing':
                continue
            if err is not None or raw is None or mtime is None:
                _record_file_error(collector, err, invalid_code='pid_file_invalid')
                continue
            pid = _parse_pid_file_bytes(raw)
            if pid is None:
                collector.error('pid_file_invalid')
                continue
            collector.add(
                pid,
                'helper',
                mtime,
                agent=agent_name,
                provider='codex',
            )
    finally:
        os.close(codex_fd)


def _collect_mobile_host_root(
    project: _ValidatedProject, collector: _Collector, registry: MobileRegistry | None,
) -> None:
    mobile_dir, path_err = _resolve_mobile_host_state_dir()
    if path_err is not None:
        collector.error(path_err)
        return
    if mobile_dir is None:
        return

    mobile_fd, mobile_st, dir_err = _open_dir_nofollow(mobile_dir)
    if dir_err == 'missing':
        return
    if dir_err is not None or mobile_fd is None or mobile_st is None:
        if dir_err == 'symlink':
            collector.error('mobile_host_symlink')
        elif dir_err == 'permission':
            collector.error('permission_denied')
        elif dir_err == 'unreadable':
            collector.error('mobile_host_unreadable')
        else:
            collector.error('mobile_host_invalid')
        return

    try:
        # Read only projects.json first; never touch credential/token files.
        entries = (registry or MobileRegistry()).bindings(mobile_fd, mobile_st, project.project_id, collector)
        if not entries or not _verify_mobile_project_binding(entries, project, collector):
            return

        payload, mtime, err = _read_json_nofollow(mobile_fd, mobile_st.st_dev, 'service.json')
        if err == 'missing':
            return
        if err is not None or payload is None or mtime is None:
            collector.error(_mobile_file_error(err))
            return

        if not _valid_schema_version(payload.get('schema_version'), frozenset({1})):
            collector.error('mobile_host_invalid')
            return
        if payload.get('record_type') != 'ccb_mobile_host_service':
            collector.error('mobile_host_invalid')
            return

        if payload.get('command_kind') != 'ccb_mobile_host_serve':
            collector.error('mobile_host_invalid')
            return

        state_dir = _parse_abs_path(payload.get('state_dir'), strict_str=True)
        if state_dir is None:
            collector.error('mobile_host_invalid')
            return
        same_state, state_err = _same_dir_stat_nofollow(state_dir, mobile_st)
        if state_err == 'symlink':
            collector.error('mobile_host_symlink')
            return
        if not same_state:
            collector.error('mobile_host_invalid')
            return

        pid, pid_ok = _parse_pid(payload.get('pid'), required=True)
        if not pid_ok or pid is None:
            collector.error('mobile_host_invalid')
            return

        started_at, started_ok = _parse_optional_timestamp(payload.get('started_at'))
        if not started_ok:
            collector.error('mobile_host_invalid')
            return

        collector.add(pid, 'shared', _upper_bound(mtime, started_at))
    finally:
        os.close(mobile_fd)


def _verify_mobile_project_binding(
    entries: list[Mapping],
    project: _ValidatedProject,
    collector: _Collector,
) -> bool:
    expected_root_st: os.stat_result | None = None
    matched = False
    binding_failed = False

    for entry in entries:
        entry_root = _parse_abs_path(entry.get('project_root'), strict_str=True)
        if entry_root is None:
            collector.error('mobile_host_binding_mismatch')
            binding_failed = True
            continue

        if expected_root_st is None:
            proj_fd, proj_st, proj_err = _open_dir_nofollow(project.project_root)
            if proj_err is not None or proj_fd is None or proj_st is None:
                if proj_err == 'symlink':
                    collector.error('mobile_host_symlink')
                else:
                    collector.error('mobile_host_binding_mismatch')
                return False
            os.close(proj_fd)
            expected_root_st = proj_st

        same_root, root_err = _same_dir_stat_nofollow(entry_root, expected_root_st)
        if root_err == 'symlink':
            collector.error('mobile_host_symlink')
            binding_failed = True
            continue
        if not same_root:
            collector.error('mobile_host_binding_mismatch')
            binding_failed = True
            continue

        entry_socket = _parse_abs_path(entry.get('ccbd_socket_path'), strict_str=True)
        if entry_socket is None or not _socket_path_matches_project(entry_socket, project):
            collector.error('mobile_host_binding_mismatch')
            binding_failed = True
            continue

        matched = True

    return matched and not binding_failed


def _resolve_mobile_host_state_dir() -> tuple[Path | None, str | None]:
    explicit = os.environ.get('CCB_MOBILE_HOST_STATE_HOME')
    if explicit is not None and explicit.strip():
        parsed = _parse_env_abs_path(explicit)
        if parsed is None:
            return None, 'mobile_host_invalid'
        return parsed, None

    xdg_state = os.environ.get('XDG_STATE_HOME')
    if xdg_state is not None and xdg_state.strip():
        parsed = _parse_env_abs_path(xdg_state)
        if parsed is None:
            return None, 'mobile_host_invalid'
        return parsed / 'ccb' / 'mobile', None

    try:
        home = Path.home()
    except RuntimeError:
        return None, None
    parsed_home = _parse_abs_path(home)
    if parsed_home is None:
        return None, 'mobile_host_invalid'
    return parsed_home / '.local' / 'state' / 'ccb' / 'mobile', None


def _socket_path_matches_project(socket_path: Path, project: _ValidatedProject) -> bool:
    normalized = _lexical_norm(socket_path)
    direct_targets = {
        _lexical_norm(project.runtime_root / 'ccbd' / 'ccbd.sock'),
        _lexical_norm(project.ccb_dir / 'ccbd' / 'ccbd.sock'),
    }
    if normalized in direct_targets:
        return True
    expected_name = f'ccbd-{project.project_id[:12]}.sock'
    return socket_path.name == expected_name and socket_path.parent.name == 'ccb-runtime'


def _open_dir_nofollow(path: Path) -> tuple[int | None, os.stat_result | None, str | None]:
    parts = path.parts
    if not parts:
        return None, None, 'not_dir'
    try:
        fd = os.open(parts[0], _DIR_OPEN_FLAGS)
    except FileNotFoundError:
        return None, None, 'missing'
    except PermissionError:
        return None, None, 'permission'
    except OSError as exc:
        return None, None, _classify_dir_open_error(exc, parts[0], parent_fd=None)

    for part in parts[1:]:
        try:
            child = os.open(part, _DIR_OPEN_FLAGS, dir_fd=fd)
        except OSError as exc:
            kind = _classify_dir_open_error(exc, part, parent_fd=fd)
            os.close(fd)
            return None, None, kind
        os.close(fd)
        fd = child

    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None, None, 'unreadable'
    if not stat.S_ISDIR(st.st_mode):
        os.close(fd)
        return None, None, 'not_dir'
    return fd, st, None


def _open_subdir_nofollow(
    parent_fd: int,
    parent_dev: int,
    name: str,
) -> tuple[int | None, os.stat_result | None, str | None]:
    if not _is_single_segment(name):
        return None, None, 'not_dir'
    try:
        fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
    except OSError as exc:
        return None, None, _classify_dir_open_error(exc, name, parent_fd=parent_fd)

    try:
        st = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None, None, 'unreadable'

    if not stat.S_ISDIR(st.st_mode):
        os.close(fd)
        return None, None, 'not_dir'
    if st.st_dev != parent_dev:
        os.close(fd)
        return None, None, 'cross_device'
    return fd, st, None


def _read_file_nofollow(
    dir_fd: int,
    dir_dev: int,
    filename: str,
    *,
    max_bytes: int,
    require_user_owned: bool = False,
) -> tuple[bytes | None, float | None, str | None]:
    if not _is_single_segment(filename):
        return None, None, 'not_regular'
    try:
        before = os.stat(filename, dir_fd=dir_fd, follow_symlinks=False)
        if stat.S_ISLNK(before.st_mode):
            return None, None, 'symlink'
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            return None, None, 'not_regular'
        fd = os.open(filename, _FILE_OPEN_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None, None, 'missing'
    except PermissionError:
        return None, None, 'permission'
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, None, 'symlink'
        if exc.errno == errno.EISDIR:
            return None, None, 'not_regular'
        if exc.errno in (errno.EACCES, errno.EPERM):
            return None, None, 'permission'
        return None, None, 'unreadable'

    try:
        handle = os.fdopen(fd, 'rb')
    except Exception:
        os.close(fd)
        return None, None, 'unreadable'

    try:
        with handle:
            fst = os.fstat(handle.fileno())
            if not os.path.samestat(before, fst) or fst.st_nlink != 1:
                return None, None, 'not_regular'
            if require_user_owned and (fst.st_uid != os.geteuid() or fst.st_mode & 0o022):
                return None, None, 'permission'
            if fst.st_dev != dir_dev:
                return None, None, 'cross_device'
            if fst.st_size > max_bytes:
                return None, None, 'oversized'
            raw = handle.read(max_bytes + 1)
    except PermissionError:
        return None, None, 'permission'
    except OSError:
        return None, None, 'unreadable'

    if len(raw) > max_bytes:
        return None, None, 'oversized'
    return raw, float(fst.st_mtime), None


def _read_json_nofollow(
    dir_fd: int,
    dir_dev: int,
    filename: str,
    *,
    max_bytes: int = MAX_METADATA_BYTES,
    require_user_owned: bool = False,
) -> tuple[dict[str, Any] | None, float | None, str | None]:
    raw, mtime, err = _read_file_nofollow(
        dir_fd, dir_dev, filename, max_bytes=max_bytes, require_user_owned=require_user_owned,
    )
    if err is not None or raw is None or mtime is None:
        return None, None, err
    try:
        data = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, None, 'corrupt'
    if not isinstance(data, dict):
        return None, None, 'corrupt'
    return data, mtime, None


def _list_dir_bounded(
    dir_fd: int,
    dir_path: Path,
    dir_st: os.stat_result,
    *,
    max_entries: int,
) -> tuple[list[str], bool, str | None]:
    names: list[str] = []
    truncated = False
    try:
        if _SUPPORTS_FD_SCANDIR:
            with os.scandir(dir_fd) as entries:
                for entry in entries:
                    if len(names) >= max_entries:
                        truncated = True
                        break
                    names.append(entry.name)
        else:
            current = os.lstat(dir_path)
            if stat.S_ISLNK(current.st_mode):
                return [], False, 'symlink'
            if not os.path.samestat(dir_st, current):
                return [], False, 'unreadable'
            with os.scandir(dir_path) as entries:
                for entry in entries:
                    if len(names) >= max_entries:
                        truncated = True
                        break
                    names.append(entry.name)
    except PermissionError:
        return [], False, 'permission'
    except FileNotFoundError:
        return [], False, 'missing'
    except OSError:
        return [], False, 'unreadable'
    names.sort()
    return names, truncated, None


def _lstat_entry_kind(dir_fd: int, name: str) -> str:
    if not _is_single_segment(name):
        return 'other'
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
    if stat.S_ISLNK(st.st_mode):
        return 'symlink'
    if stat.S_ISDIR(st.st_mode):
        return 'dir'
    return 'other'


def _same_dir_stat_nofollow(
    candidate: Path,
    expected_st: os.stat_result,
) -> tuple[bool, str | None]:
    fd, st, err = _open_dir_nofollow(candidate)
    if err is not None or fd is None or st is None:
        return False, err
    os.close(fd)
    return os.path.samestat(st, expected_st), None


def _classify_dir_open_error(exc: OSError, name: str, *, parent_fd: int | None) -> str:
    if exc.errno == errno.ENOENT:
        return 'missing'
    if exc.errno == errno.ELOOP:
        return 'symlink'
    if exc.errno == errno.ENOTDIR:
        if _is_symlink_entry(name, parent_fd=parent_fd):
            return 'symlink'
        return 'not_dir'
    if exc.errno in (errno.EACCES, errno.EPERM):
        return 'permission'
    return 'unreadable'


def _is_symlink_entry(name: str, *, parent_fd: int | None) -> bool:
    try:
        st = os.lstat(name, dir_fd=parent_fd) if parent_fd is not None else os.lstat(name)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode)


def _record_file_error(collector: _Collector, err: str | None, *, invalid_code: str) -> None:
    if err == 'symlink':
        collector.error('metadata_symlink')
    elif err == 'permission':
        collector.error('permission_denied')
    elif err == 'unreadable':
        collector.error('metadata_unreadable')
    else:
        collector.error(invalid_code)


def _mobile_file_error(err: str | None) -> str:
    if err == 'symlink':
        return 'mobile_host_symlink'
    if err == 'permission':
        return 'permission_denied'
    if err == 'unreadable':
        return 'mobile_host_unreadable'
    if err == 'oversized':
        return 'metadata_limit'
    return 'mobile_host_invalid'


def _parse_pid_file_bytes(raw: bytes) -> int | None:
    try:
        text = raw.decode('utf-8').strip()
    except UnicodeDecodeError:
        return None
    if not text:
        return None
    if text.startswith('{'):
        try:
            decoded = json.loads(text)
        except (ValueError, RecursionError):
            return None
        if not isinstance(decoded, dict):
            return None
        generation = decoded.get('generation')
        if generation is not None and not isinstance(generation, str):
            return None
        pid, ok = _parse_pid(decoded.get('pid'), required=True)
        return pid if ok else None
    if _PID_TEXT_RE.fullmatch(text) is None:
        return None
    pid = int(text)
    return pid if 1 <= pid <= _MAX_PID else None


def _parse_pid(value: object, *, required: bool) -> tuple[int | None, bool]:
    if value is None:
        return None, not required
    if type(value) is not int:
        return None, False
    if value < 1 or value > _MAX_PID:
        return None, False
    return value, True


def _parse_optional_timestamp(value: object) -> tuple[float | None, bool]:
    if value is None:
        return None, True
    if not isinstance(value, str):
        return None, False
    text = value.strip()
    if not text or len(text) > 64 or ('T' not in text and 't' not in text and ' ' not in text):
        return None, False
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None, False
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None, False
    ts = parsed.timestamp()
    if not math.isfinite(ts) or ts <= 0.0:
        return None, False
    return float(ts), True


def _upper_bound(file_mtime: float, *timestamps: float | None) -> float:
    bound = float(file_mtime)
    for ts in timestamps:
        if ts is not None and ts < bound:
            bound = ts
    return bound


def _valid_schema_version(value: object, allowed: frozenset[int]) -> bool:
    return type(value) is int and value in allowed


def _matches_project_id(value: object, expected: str) -> bool:
    return isinstance(value, str) and value == expected


def _is_safe_agent_dir_name(name: str) -> bool:
    return _AGENT_DIR_RE.fullmatch(name) is not None and name not in RESERVED_AGENT_NAMES


def _normalize_agent_field(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or _AGENT_NAME_RE.fullmatch(text) is None:
        return None
    normalized = text.lower()
    if normalized in RESERVED_AGENT_NAMES:
        return None
    return normalized


def _normalize_provider(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if normalized in _PROVIDERS else None


def _parse_abs_path(value: object, *, strict_str: bool = False) -> Path | None:
    if strict_str:
        if not isinstance(value, str):
            return None
        raw = value
    else:
        if not isinstance(value, (str, Path)):
            return None
        raw = str(value)
    if '\x00' in raw or not raw.startswith('/') or re.search(r'[\ud800-\udfff]', raw):
        return None
    candidate = Path(raw)
    return None if '..' in candidate.parts else candidate


def _parse_env_abs_path(raw: str) -> Path | None:
    text = raw.strip()
    if not text or '\x00' in text:
        return None
    try:
        expanded = Path(text).expanduser()
    except Exception:
        return None
    if not expanded.is_absolute() or '..' in expanded.parts:
        return None
    normalized = Path(os.path.normpath(str(expanded)))
    if not normalized.is_absolute() or '..' in normalized.parts:
        return None
    return normalized


def _is_single_segment(name: str) -> bool:
    return (
        isinstance(name, str)
        and bool(name)
        and name not in {'.', '..'}
        and '/' not in name
        and '\\' not in name
        and '\x00' not in name
    )


def _lexical_norm(path: Path) -> str:
    return os.path.normpath(str(path))


__all__ = [
    'MAX_AGENTS',
    'MAX_METADATA_BYTES',
    'MAX_MOBILE_PROJECTS',
    'MAX_PID_FILE_BYTES',
    'MAX_ROOTS',
    'Root',
    'MobileRegistry',
    'collect_roots',
]
