"""Read-only cleanup preview and shared in-project cleanup planner (``cleanup_preview``).

Provides the single side-effect-free allowlist, retention, and bounded nofollow
in-project candidate planner shared by both ``preview_cleanup`` and
``cli.services.cleanup.cleanup_project_storage``.

Guarantees
----------
- Strictly read-only: never deletes, creates, migrates, or acquires file locks.
- Strictly in-project: inspects only the project's validated ``ccb_dir`` and
  ``runtime_root``; never accesses ``$HOME``, ``$XDG_CACHE_HOME``, or external
  legacy cache buckets.
- Strictly nofollow and single-device: verifies every ancestor component of each
  root, opens directories with ``O_NOFOLLOW | O_DIRECTORY``, never follows
  symlinks, never opens multi-linked projection markers, and rejects device
  crossings for both directories and regular files.
- Fail-closed: any guard blocker, untrusted project/root, symlinked top-level
  runtime directory, or scan error (permission, vanished entry, mount point,
  depth/candidate/directory/identity budget, I/O error) yields ``blocked=True``
  with ``null`` totals and empty ``by_category`` so incomplete scans never
  promise reclaimable capacity.
- Conservative hard-link accounting: non-directory objects with ``st_nlink > 1``
  contribute ``st_blocks * 512`` only when all hard links are covered by the
  candidate deletion set (``seen_links >= st_nlink``); otherwise ``0``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .discovery import ResourceProject

SCHEMA_VERSION = 1
REPORT = 'cleanup_preview'
SCOPE = 'project'

# Shared allowlists and retention rules reused by cli.services.cleanup.
SAFE_GEMINI_CACHE_RELS: tuple[Path, ...] = (
    Path('.npm') / '_cacache',
    Path('.cache') / 'node-gyp',
    Path('.cache') / 'vscode-ripgrep',
)
SAFE_CLAUDE_CACHE_RELS: tuple[Path, ...] = (
    Path('.cache') / 'claude',
    Path('.npm') / '_logs',
    Path('.claude') / 'cache',
    Path('.claude') / 'telemetry',
    Path('.claude') / 'paste-cache',
    Path('.claude') / 'plugins' / 'marketplaces',
)
LEGACY_PROJECT_CACHE_PROVIDERS: tuple[str, ...] = ('claude', 'gemini')
PANE_CRASH_LOG_MAX_AGE_SECONDS = 7 * 24 * 60 * 60
PANE_CRASH_LOG_MAX_KEEP_PER_RUNTIME = 50

# Static allowlists imported by Config UI for localization and payload validation.
CLEANUP_CATEGORIES: frozenset[str] = frozenset(
    {
        'claude_version_cache',
        'claude_tool_cache',
        'gemini_tool_cache',
        'legacy_claude_cache_link',
        'legacy_project_cache',
        'pane_crash_log',
    }
)
SKIP_REASON_CODES: frozenset[str] = frozenset(
    {
        'versions_dir_is_symlink',
        'current_version_symlink_unresolved',
        'legacy_cache_still_referenced',
        'symlink_not_removed',
        'path_out_of_bounds',
    }
)
PREVIEW_ERROR_CODES: frozenset[str] = frozenset(
    {
        'project_untrusted',
        'root_missing',
        'root_via_symlink',
        'root_not_directory',
        'permission_denied',
        'vanished',
        'io_error',
        'mount_point_skipped',
        'max_depth_exceeded',
        'candidate_budget_exceeded',
        'directory_budget_exceeded',
        'identity_budget_exceeded',
        'allocated_blocks_unsupported',
        'guard_error',
    }
)

# Fixed traversal and identity bounds so preview memory and latency stay bounded.
MAX_AGENTS = 4096
MAX_RUNTIMES_PER_AGENT = 256
MAX_CANDIDATES = 50_000
MAX_DEPTH = 256
MAX_TRACKED_DIRECTORIES = 100_000
MAX_TRACKED_LINKS = 100_000

_BLOCK_UNIT = 512
_MOUNT_POINT_REPARSE_TAG = 0xA0000003  # Windows junction
_MAX_MARKER_BYTES = 64 * 1024
_PROJECTION_RECORD_TYPE = 'ccb_projected_asset'
_PROJECTION_LABEL = 'claude-binary-versions'
_CRASH_LOG_PREFIX = 'pane-crash-'
_CRASH_LOG_SUFFIX = '.log'
_STATIC_CODE_RE = re.compile(r'^[a-z][a-z0-9_]{0,79}$')
_VANISHED_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR})
_PERMISSION_ERRNOS = frozenset({errno.EACCES, errno.EPERM})
_SHARED_CATEGORY = object()
_TRUST_BLOCKER_CODES = frozenset(
    {
        'project_identity_missing',
        'project_identity_conflict',
        'project_identity_relocated',
        'project_identity_untrusted',
        'project_runtime_untrusted',
        'project_untrusted',
    }
)
_FD_SCAN = (
    os.open in os.supports_dir_fd
    and os.scandir in os.supports_fd
    and hasattr(os, 'O_NOFOLLOW')
    and hasattr(os, 'O_DIRECTORY')
)

__all__ = [
    'CLEANUP_CATEGORIES',
    'CleanupCandidate',
    'CleanupPlan',
    'LEGACY_PROJECT_CACHE_PROVIDERS',
    'MAX_AGENTS',
    'MAX_CANDIDATES',
    'MAX_DEPTH',
    'MAX_RUNTIMES_PER_AGENT',
    'MAX_TRACKED_DIRECTORIES',
    'MAX_TRACKED_LINKS',
    'PANE_CRASH_LOG_MAX_AGE_SECONDS',
    'PANE_CRASH_LOG_MAX_KEEP_PER_RUNTIME',
    'PREVIEW_ERROR_CODES',
    'PlannedSkip',
    'REPORT',
    'SAFE_CLAUDE_CACHE_RELS',
    'SAFE_GEMINI_CACHE_RELS',
    'SCHEMA_VERSION',
    'SCOPE',
    'SKIP_REASON_CODES',
    'claude_version_keep_paths',
    'claude_version_sort_key',
    'looks_like_claude_version_name',
    'plan_in_project_cleanup',
    'preview_cleanup',
    'select_prunable_pane_crash_logs',
]


@dataclass(frozen=True)
class CleanupCandidate:
    category: str
    provider: str
    kind: str
    reason: str
    path: Path
    root: Path
    stat_result: os.stat_result
    extra_entries: tuple[tuple[Path, os.stat_result], ...] = ()
    detach_home: Path | None = None


@dataclass(frozen=True)
class PlannedSkip:
    provider: str
    path: Path
    reason: str


@dataclass(frozen=True)
class CleanupPlan:
    candidates: tuple[CleanupCandidate, ...]
    skipped: tuple[PlannedSkip, ...]
    errors: dict[str, int]
    blocked: bool = False


def looks_like_claude_version_name(value: str) -> bool:
    if not value or not value[0].isdigit():
        return False
    return all(item.isalnum() or item in {'.', '_', '-'} for item in value)


def claude_version_sort_key(value: str) -> tuple[tuple[int, object], ...]:
    parts: list[tuple[int, object]] = []
    for item in value.replace('-', '.').split('.'):
        if item.isdecimal():
            parts.append((1, int(item)))
        else:
            parts.append((0, item))
    return tuple(parts)


def claude_version_keep_paths(versions: Mapping[Path, os.stat_result], *, active_name: str) -> set[Path]:
    keep = {path for path in versions if path.name == active_name}
    rollback = max(
        (path for path in versions if path not in keep),
        key=lambda path: (claude_version_sort_key(path.name), versions[path].st_mtime, path.name),
        default=None,
    )
    if rollback is not None:
        keep.add(rollback)
    return keep


def select_prunable_pane_crash_logs(
    logs: Mapping[Path, os.stat_result],
    *,
    now: float,
    max_keep: int = PANE_CRASH_LOG_MAX_KEEP_PER_RUNTIME,
    max_age_seconds: int = PANE_CRASH_LOG_MAX_AGE_SECONDS,
) -> list[Path]:
    ordered = sorted(
        logs,
        key=lambda path: (logs[path].st_mtime, path.name),
        reverse=True,
    )
    prunable: list[Path] = []
    for index, path in enumerate(ordered):
        age = now - logs[path].st_mtime
        if index < max_keep and age < max_age_seconds:
            continue
        prunable.append(path)
    return prunable


def cleanup_blockers(project: ResourceProject) -> dict[str, int]:
    from .cleanup_guards import cleanup_blockers as _guard_cleanup_blockers

    return _guard_cleanup_blockers(project)


def plan_in_project_cleanup(
    runtime_state_root: Path,
    *,
    root_stat: os.stat_result | None = None,
    now: float | None = None,
) -> CleanupPlan:
    """Build a bounded, read-only, nofollow in-project cleanup plan.

    Shared by both ``preview_cleanup`` and ``cli.services.cleanup`` so both
    enforce identical allowlists, retention thresholds, and symlink containment.
    """
    errors: dict[str, int] = {}
    if root_stat is None:
        failure, verified_stat = _root_status(_lexical_normpath(runtime_state_root))
        if failure is not None or verified_stat is None:
            _record_count(errors, failure or 'io_error')
            return CleanupPlan(candidates=(), skipped=(), errors=errors, blocked=True)
        root_stat = verified_stat

    root_path = Path(runtime_state_root)
    root_dev = root_stat.st_dev
    planner = _Planner(root_dev=root_dev, errors=errors)

    agents_state, agents_st = _step_subdir(root_path, 'agents', expected_dev=root_dev)
    if agents_state == 'symlink':
        planner.error('root_via_symlink')
        return CleanupPlan(candidates=(), skipped=(), errors=errors, blocked=True)

    shared_cache_state, shared_cache_st = _step_subdir(root_path, 'shared-cache', expected_dev=root_dev)
    if shared_cache_state == 'symlink':
        planner.error('root_via_symlink')
        return CleanupPlan(candidates=(), skipped=(), errors=errors, blocked=True)

    shared_cache_dir = root_path / 'shared-cache'
    shared_claude_real_versions: str | None = None
    if shared_cache_state == 'ok' and isinstance(shared_cache_st, os.stat_result):
        shared_claude_state, _ = _step_subdir(shared_cache_dir, 'claude', expected_dev=root_dev)
        if shared_claude_state == 'ok':
            shared_claude_real_versions = _lexical_normpath(shared_cache_dir / 'claude' / 'versions')
    elif shared_cache_state == 'mount':
        planner.error('mount_point_skipped')
    elif shared_cache_state == 'error':
        planner.error(str(shared_cache_st))

    claude_cache_referenced = False
    claude_cache_ref_unknown = False
    current_time = time.time() if now is None else float(now)

    if agents_state == 'ok' and isinstance(agents_st, os.stat_result):
        claude_cache_referenced, claude_cache_ref_unknown = _plan_agents(
            planner,
            root_path / 'agents',
            agents_st,
            shared_claude_real_versions=shared_claude_real_versions,
            now=current_time,
        )
    elif agents_state == 'mount':
        planner.error('mount_point_skipped')
    elif agents_state == 'error':
        planner.error(str(agents_st))

    if shared_cache_state == 'ok' and isinstance(shared_cache_st, os.stat_result):
        _plan_shared_cache(
            planner,
            shared_cache_dir,
            claude_cache_referenced=claude_cache_referenced,
            claude_cache_ref_unknown=claude_cache_ref_unknown,
        )

    return CleanupPlan(
        candidates=tuple(planner.candidates),
        skipped=tuple(planner.skipped),
        errors=errors,
        blocked=bool(errors),
    )


def preview_cleanup(project: ResourceProject) -> dict[str, object]:
    """Preview eligible in-project cleanup candidates strictly read-only."""
    observed_at = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
    ccb_dir, runtime_state_root, roots, project_errors, trusted, identity_status, runtime_status = (
        _validated_project(project)
    )
    errors: dict[str, int] = {}
    blocked = False

    from .cleanup_guards import BLOCKER_REASON_CODES

    raw_blockers = cleanup_blockers(project)
    if not isinstance(raw_blockers, Mapping):
        _record_count(errors, 'guard_error')
        blocked = True
    else:
        for reason, count in raw_blockers.items():
            if reason not in BLOCKER_REASON_CODES or isinstance(count, bool) or not isinstance(count, int) or count <= 0:
                reason, count = 'guard_error', 1
            _record_count(errors, reason, count)
            blocked = True

    if not trusted or identity_status != 'ok' or runtime_status not in {'in_project', 'ok'} or project_errors:
        blocked = True
        if not (set(errors) & _TRUST_BLOCKER_CODES):
            for reason, count in project_errors.items():
                _record_count(errors, reason, count)
            if not trusted or not errors:
                _record_count(errors, 'project_untrusted')

    root_stats: dict[str, os.stat_result] = {}
    for _, root_path in roots:
        failure, st = _root_status(root_path)
        if failure is not None or st is None:
            _record_count(errors, failure or 'io_error')
            blocked = True
        else:
            root_stats[root_path] = st

    for required_root in (ccb_dir, runtime_state_root):
        if required_root not in root_stats:
            failure, st = _root_status(required_root)
            if failure is not None or st is None:
                _record_count(errors, failure or 'io_error')
                blocked = True
            else:
                root_stats[required_root] = st

    if blocked:
        return _blocked_report(observed_at=observed_at, errors=errors)

    runtime_root_path = Path(runtime_state_root)
    runtime_root_stat = root_stats[runtime_state_root]
    plan = plan_in_project_cleanup(runtime_root_path, root_stat=runtime_root_stat)
    if plan.blocked or plan.errors:
        for reason, count in plan.errors.items():
            _record_count(errors, reason, count)
        return _blocked_report(observed_at=observed_at, errors=errors)

    scan = _PreviewScan(
        blocks_supported=_blocks_supported(),
        root_dev=runtime_root_stat.st_dev,
        errors=errors,
    )
    if not scan.blocks_supported:
        scan.error('allocated_blocks_unsupported')

    for skip in plan.skipped:
        if skip.reason in SKIP_REASON_CODES:
            scan.skip(skip.reason)

    for candidate in plan.candidates:
        if candidate.kind == 'legacy_cache_link':
            scan.measure_link_candidate(
                candidate.category,
                (candidate.path, candidate.stat_result),
                extra_entries=candidate.extra_entries,
            )
        else:
            scan.measure_candidate(candidate.category, candidate.path, candidate.stat_result)
        if scan.has_fatal_error():
            return _blocked_report(observed_at=observed_at, errors=scan.errors)

    return _report(scan, observed_at=observed_at)


def _validated_project(
    project: object,
) -> tuple[str, str, list[tuple[str, str]], dict[str, int], bool, str, str]:
    project_root = getattr(project, 'project_root', None)
    _validated_abs_path(project_root)

    ccb_dir = _validated_abs_path(getattr(project, 'ccb_dir', None))
    raw_runtime_root = getattr(project, 'runtime_root', None)
    runtime_state_root = ccb_dir if raw_runtime_root is None else _validated_abs_path(raw_runtime_root)

    roots = getattr(project, 'roots', None)
    if not isinstance(roots, (list, tuple)) or not roots:
        raise ValueError('invalid_project_scope')
    validated_roots: list[tuple[str, str]] = []
    for root in roots:
        try:
            kind, path = root
        except (TypeError, ValueError):
            raise ValueError('invalid_project_scope') from None
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError('invalid_project_scope')
        validated_roots.append((kind, _validated_abs_path(path)))

    trusted = getattr(project, 'trusted', None)
    if not isinstance(trusted, bool):
        raise ValueError('invalid_project_scope')

    identity_status = getattr(project, 'identity_status', 'ok' if trusted else 'missing')
    if not isinstance(identity_status, str) or not identity_status.strip():
        raise ValueError('invalid_project_scope')

    runtime_status = getattr(project, 'runtime_status', 'in_project')
    if not isinstance(runtime_status, str) or not runtime_status.strip():
        raise ValueError('invalid_project_scope')

    raw_errors = getattr(project, 'errors_by_reason', None)
    errors: dict[str, int] = {}
    if raw_errors is not None:
        if not isinstance(raw_errors, Mapping):
            raise ValueError('invalid_project_scope')
        for reason, count in raw_errors.items():
            if (
                not isinstance(reason, str)
                or not _STATIC_CODE_RE.fullmatch(reason)
                or isinstance(count, bool)
                or not isinstance(count, int)
                or count < 0
            ):
                raise ValueError('invalid_project_scope')
            if count > 0:
                errors[reason] = errors.get(reason, 0) + count

    return ccb_dir, runtime_state_root, validated_roots, errors, trusted, identity_status, runtime_status


def _validated_abs_path(value: object) -> str:
    if not isinstance(value, (str, Path)):
        raise ValueError('invalid_project_scope')
    raw = str(value)
    if not raw or '\x00' in raw:
        raise ValueError('invalid_project_scope')
    path = Path(raw)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('invalid_project_scope')
    return os.path.normpath(os.path.normcase(raw))


def _blocks_supported() -> bool:
    return hasattr(os.stat_result, 'st_blocks')


def _root_status(path: str) -> tuple[str | None, os.stat_result | None]:
    """Verify every path component up to ``path`` is a real non-symlink directory."""
    parsed = Path(path)
    directory = parsed.anchor
    ancestors = [directory]
    for part in parsed.parts[1:]:
        directory = os.path.join(directory, part)
        ancestors.append(directory)
    st: os.stat_result | None = None
    for component in ancestors:
        try:
            st = os.lstat(component)
        except OSError as exc:
            if exc.errno in _VANISHED_ERRNOS:
                return 'root_missing', None
            return _error_reason(exc), None
        if _is_link(st):
            return 'root_via_symlink', None
    if st is None or not stat.S_ISDIR(st.st_mode):
        return 'root_not_directory', None
    return None, st


def _step_subdir(
    parent: Path,
    name: str,
    *,
    expected_dev: int,
) -> tuple[str, os.stat_result | str | None]:
    candidate = parent / name
    try:
        st = os.lstat(candidate)
    except OSError as exc:
        if exc.errno in _VANISHED_ERRNOS:
            return 'missing', None
        return 'error', _error_reason(exc)
    if _is_link(st):
        return 'symlink', None
    if not stat.S_ISDIR(st.st_mode):
        return 'not_dir', st
    if st.st_dev != expected_dev:
        return 'mount', None
    return 'ok', st


def _walk_subdirs(
    base: Path,
    parts: tuple[str, ...],
    *,
    expected_dev: int,
) -> tuple[str, Path | str | None, os.stat_result | None]:
    current = base
    last_st: os.stat_result | None = None
    for part in parts:
        state, payload = _step_subdir(current, part, expected_dev=expected_dev)
        if state != 'ok':
            return state, payload if isinstance(payload, str) else None, None
        assert isinstance(payload, os.stat_result)
        current = current / part
        last_st = payload
    return 'ok', current, last_st


class _Directory:
    """Pin an opened directory for safe nofollow traversal."""

    def __init__(self, path: str, expected: os.stat_result, parent_fd: int | None = None) -> None:
        self.fd: int | None = None
        if not _FD_SCAN:
            current = os.lstat(path)
            if _is_link(current) or not os.path.samestat(expected, current):
                raise OSError(errno.ENOTDIR, 'directory_changed')
            self.entries = os.scandir(path)
            return

        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parts = Path(path).parts if parent_fd is None else (os.path.basename(path),)
        fd = os.open(parts[0], flags, dir_fd=parent_fd)
        try:
            for part in parts[1:]:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            if not os.path.samestat(expected, os.fstat(fd)):
                raise OSError(errno.ENOTDIR, 'directory_changed')
            self.entries = os.scandir(fd)
            self.fd = fd
        finally:
            if self.fd is None:
                os.close(fd)

    def close(self) -> None:
        self.entries.close()
        if self.fd is not None:
            os.close(self.fd)


class _Planner:
    """Bounded read-only candidate and skip collector."""

    def __init__(self, *, root_dev: int, errors: dict[str, int]) -> None:
        self.root_dev = root_dev
        self.errors = errors
        self.candidates: list[CleanupCandidate] = []
        self.skipped: list[PlannedSkip] = []

    def error(self, reason: str) -> None:
        _record_count(self.errors, reason)

    def scan_error(self, exc: OSError) -> None:
        self.error(_error_reason(exc))

    def skip(self, provider: str, path: Path, reason: str) -> None:
        if len(self.skipped) >= MAX_CANDIDATES:
            self.error('candidate_budget_exceeded')
            return
        self.skipped.append(PlannedSkip(provider=provider, path=path, reason=reason))

    def add_candidate(self, candidate: CleanupCandidate) -> bool:
        if len(self.candidates) >= MAX_CANDIDATES:
            self.error('candidate_budget_exceeded')
            return False
        self.candidates.append(candidate)
        return True


def _list_entries(
    planner: _Planner,
    directory: Path,
    expected_stat: os.stat_result,
    *,
    limit: int,
) -> list[tuple[str, os.stat_result]]:
    try:
        pinned = _Directory(str(directory), expected_stat)
    except OSError as exc:
        planner.scan_error(exc)
        return []
    items: list[tuple[str, os.stat_result]] = []
    try:
        while True:
            try:
                entry = next(pinned.entries)
            except StopIteration:
                break
            except OSError as exc:
                planner.scan_error(exc)
                break
            if len(items) >= limit:
                planner.error('candidate_budget_exceeded')
                break
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                planner.scan_error(exc)
                continue
            items.append((entry.name, st))
    finally:
        pinned.close()
    items.sort(key=lambda pair: pair[0])
    return items


def _plan_agents(
    planner: _Planner,
    agents_dir: Path,
    agents_stat: os.stat_result,
    *,
    shared_claude_real_versions: str | None,
    now: float,
) -> tuple[bool, bool]:
    claude_cache_referenced = False
    claude_cache_ref_unknown = False
    entries = _list_entries(planner, agents_dir, agents_stat, limit=MAX_AGENTS)
    for name, st in entries:
        if planner.errors:
            break
        agent_dir = agents_dir / name
        if _is_link(st):
            planner.skip('agent', agent_dir, 'path_out_of_bounds')
            claude_cache_ref_unknown = True
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        if st.st_dev != planner.root_dev:
            planner.error('mount_point_skipped')
            continue

        ps_state, ps_st = _step_subdir(agent_dir, 'provider-state', expected_dev=planner.root_dev)
        if ps_state == 'symlink':
            planner.skip('agent', agent_dir / 'provider-state', 'path_out_of_bounds')
            claude_cache_ref_unknown = True
        elif ps_state == 'mount':
            planner.error('mount_point_skipped')
        elif ps_state == 'error':
            planner.error(str(ps_st))
            claude_cache_ref_unknown = True
        elif ps_state == 'ok':
            provider_state_dir = agent_dir / 'provider-state'
            ref, ref_unknown = _plan_claude_agent(
                planner,
                provider_state_dir,
                shared_claude_real_versions=shared_claude_real_versions,
            )
            claude_cache_referenced = claude_cache_referenced or ref
            claude_cache_ref_unknown = claude_cache_ref_unknown or ref_unknown
            _plan_gemini_agent(planner, provider_state_dir)

        _plan_agent_crash_logs(planner, agent_dir, now=now)
    return claude_cache_referenced, claude_cache_ref_unknown


def _plan_claude_agent(
    planner: _Planner,
    provider_state_dir: Path,
    *,
    shared_claude_real_versions: str | None,
) -> tuple[bool, bool]:
    state, payload, _ = _walk_subdirs(
        provider_state_dir,
        ('claude', 'home'),
        expected_dev=planner.root_dev,
    )
    if state == 'symlink':
        planner.skip('claude', provider_state_dir / 'claude' / 'home', 'path_out_of_bounds')
        return False, True
    if state == 'mount':
        planner.error('mount_point_skipped')
        return False, False
    if state == 'error':
        planner.error(str(payload or 'io_error'))
        return False, True
    if state != 'ok' or not isinstance(payload, Path):
        return False, False

    home = payload
    ref, ref_unknown = _plan_claude_versions(
        planner,
        home,
        shared_claude_real_versions=shared_claude_real_versions,
    )
    _plan_rebuildable_caches(
        planner,
        home,
        rels=SAFE_CLAUDE_CACHE_RELS,
        provider='claude',
        category='claude_tool_cache',
        reason='rebuildable_claude_cache',
    )
    return ref, ref_unknown


def _plan_claude_versions(
    planner: _Planner,
    home: Path,
    *,
    shared_claude_real_versions: str | None,
) -> tuple[bool, bool]:
    state, payload, _ = _walk_subdirs(
        home,
        ('.local', 'share', 'claude'),
        expected_dev=planner.root_dev,
    )
    if state == 'symlink':
        planner.skip('claude', home / '.local' / 'share' / 'claude' / 'versions', 'path_out_of_bounds')
        return False, True
    if state == 'mount':
        planner.error('mount_point_skipped')
        return False, False
    if state == 'error':
        planner.error(str(payload or 'io_error'))
        return False, True
    if state != 'ok' or not isinstance(payload, Path):
        return False, False

    versions_dir = payload / 'versions'
    try:
        versions_st = os.lstat(versions_dir)
    except OSError as exc:
        if exc.errno in _VANISHED_ERRNOS:
            return False, False
        planner.scan_error(exc)
        return False, True

    if _is_link(versions_st):
        return _plan_symlinked_claude_versions(
            planner,
            home,
            versions_dir,
            versions_st,
            shared_claude_real_versions=shared_claude_real_versions,
        )

    if not stat.S_ISDIR(versions_st.st_mode):
        return False, False
    if versions_st.st_dev != planner.root_dev:
        planner.error('mount_point_skipped')
        return False, False

    entries = _list_entries(planner, versions_dir, versions_st, limit=MAX_CANDIDATES)
    version_stats: dict[Path, os.stat_result] = {}
    for name, st in entries:
        if not looks_like_claude_version_name(name):
            continue
        path = versions_dir / name
        if _is_link(st):
            planner.skip('claude', path, 'symlink_not_removed')
            continue
        if st.st_dev != planner.root_dev:
            planner.error('mount_point_skipped')
            continue
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            continue
        version_stats[path] = st

    if not version_stats:
        return False, False

    active_name = _safe_current_claude_version_name(home, versions_dir, planner=planner)
    if not active_name or versions_dir / active_name not in version_stats:
        planner.skip('claude', versions_dir, 'current_version_symlink_unresolved')
        return False, False

    keep = claude_version_keep_paths(version_stats, active_name=active_name)
    for path in version_stats:
        if path in keep:
            continue
        planner.add_candidate(
            CleanupCandidate(
                category='claude_version_cache',
                provider='claude',
                kind='version_cache',
                reason='old_claude_version_cache',
                path=path,
                root=versions_dir,
                stat_result=version_stats[path],
            )
        )
    return False, False


def _plan_symlinked_claude_versions(
    planner: _Planner,
    home: Path,
    versions_dir: Path,
    versions_st: os.stat_result,
    *,
    shared_claude_real_versions: str | None,
) -> tuple[bool, bool]:
    if versions_st.st_dev != planner.root_dev:
        planner.error('mount_point_skipped')
        return False, True
    try:
        raw_target = os.readlink(versions_dir)
    except OSError as exc:
        planner.scan_error(exc)
        return False, True

    lexical_target = _lexical_symlink_target(versions_dir, raw_target)
    if shared_claude_real_versions is not None and lexical_target == shared_claude_real_versions:
        extra_entries: list[tuple[Path, os.stat_result]] = []
        bin_state, bin_dir, _ = _walk_subdirs(home, ('.local', 'bin'), expected_dev=planner.root_dev)
        if bin_state == 'mount':
            planner.error('mount_point_skipped')
            return False, True
        if bin_state == 'error':
            planner.error(str(bin_dir or 'io_error'))
            return False, True
        if bin_state == 'ok' and isinstance(bin_dir, Path):
            exec_link = bin_dir / 'claude'
            try:
                exec_st = os.lstat(exec_link)
            except OSError as exc:
                exec_st = None
                if exc.errno not in _VANISHED_ERRNOS:
                    planner.scan_error(exc)
                    return False, True
            if exec_st is not None and _is_link(exec_st):
                if exec_st.st_dev != planner.root_dev:
                    planner.error('mount_point_skipped')
                    return False, True
                try:
                    exec_raw = os.readlink(exec_link)
                except OSError as exc:
                    planner.scan_error(exc)
                    return False, True
                exec_target = _lexical_symlink_target(exec_link, exec_raw)
                if _lexical_is_within(exec_target, shared_claude_real_versions):
                    extra_entries.append((exec_link, exec_st))

        marker = Path(f'{versions_dir}.ccb-projection.json')
        marker_st = _matching_projection_marker_stat(
            marker,
            expected_source=shared_claude_real_versions,
            planner=planner,
        )
        if marker_st is not None:
            extra_entries.append((marker, marker_st))

        planner.add_candidate(
            CleanupCandidate(
                category='legacy_claude_cache_link',
                provider='claude',
                kind='legacy_cache_link',
                reason='legacy_claude_binary_cache_detached',
                path=versions_dir,
                root=home,
                stat_result=versions_st,
                extra_entries=tuple(extra_entries),
                detach_home=home,
            )
        )
        return False, False

    planner.skip('claude', versions_dir, 'versions_dir_is_symlink')
    return False, True


def _safe_current_claude_version_name(
    home: Path,
    versions_dir: Path,
    *,
    planner: _Planner,
) -> str | None:
    bin_state, bin_dir, _ = _walk_subdirs(home, ('.local', 'bin'), expected_dev=planner.root_dev)
    if bin_state == 'mount':
        planner.error('mount_point_skipped')
        return None
    if bin_state == 'error':
        planner.error(str(bin_dir or 'io_error'))
        return None
    if bin_state != 'ok' or not isinstance(bin_dir, Path):
        return None

    link = bin_dir / 'claude'
    try:
        link_st = os.lstat(link)
    except OSError as exc:
        if exc.errno not in _VANISHED_ERRNOS:
            planner.scan_error(exc)
        return None
    if link_st.st_dev != planner.root_dev:
        planner.error('mount_point_skipped')
        return None
    if not _is_link(link_st):
        return None
    try:
        raw_target = os.readlink(link)
    except OSError as exc:
        planner.scan_error(exc)
        return None

    # Normalizing "link/.." lexically can identify the wrong active binary.
    # Only leading parent steps on relative links have verified real ancestors.
    parts = Path(raw_target).parts
    for index, part in enumerate(parts):
        if part == '..' and index and parts[index - 1] != '..':
            return None
    norm_versions = _lexical_normpath(versions_dir)
    norm_target = _lexical_symlink_target(link, raw_target)
    try:
        rel = Path(norm_target).relative_to(Path(norm_versions))
    except ValueError:
        return None
    if not rel.parts or '..' in rel.parts:
        return None

    # Verify target exists inside versions_dir without following any symlinks.
    current = versions_dir
    for idx, part in enumerate(rel.parts):
        current = current / part
        try:
            st = os.lstat(current)
        except OSError as exc:
            if exc.errno not in _VANISHED_ERRNOS:
                planner.scan_error(exc)
            return None
        if _is_link(st):
            return None
        if st.st_dev != planner.root_dev:
            planner.error('mount_point_skipped')
            return None
        is_last = idx == len(rel.parts) - 1
        if not is_last and not stat.S_ISDIR(st.st_mode):
            return None
        if is_last and not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            return None
    return rel.parts[0]


def _plan_gemini_agent(planner: _Planner, provider_state_dir: Path) -> None:
    state, payload, _ = _walk_subdirs(
        provider_state_dir,
        ('gemini', 'home'),
        expected_dev=planner.root_dev,
    )
    if state == 'symlink':
        planner.skip('gemini', provider_state_dir / 'gemini' / 'home', 'path_out_of_bounds')
        return
    if state == 'mount':
        planner.error('mount_point_skipped')
        return
    if state == 'error':
        planner.error(str(payload or 'io_error'))
        return
    if state != 'ok' or not isinstance(payload, Path):
        return
    _plan_rebuildable_caches(
        planner,
        payload,
        rels=SAFE_GEMINI_CACHE_RELS,
        provider='gemini',
        category='gemini_tool_cache',
        reason='rebuildable_gemini_cache',
    )


def _plan_rebuildable_caches(
    planner: _Planner,
    home: Path,
    *,
    rels: tuple[Path, ...],
    provider: str,
    category: str,
    reason: str,
) -> None:
    for relative in rels:
        parts = relative.parts
        parent_state, parent_payload, _ = _walk_subdirs(home, parts[:-1], expected_dev=planner.root_dev)
        if parent_state in {'missing', 'not_dir'}:
            continue
        if parent_state == 'symlink':
            planner.skip(provider, home / relative, 'path_out_of_bounds')
            continue
        if parent_state == 'mount':
            planner.error('mount_point_skipped')
            continue
        if parent_state == 'error':
            planner.error(str(parent_payload or 'io_error'))
            continue
        assert isinstance(parent_payload, Path)

        candidate = parent_payload / parts[-1]
        try:
            st = os.lstat(candidate)
        except OSError as exc:
            if exc.errno not in _VANISHED_ERRNOS:
                planner.scan_error(exc)
            continue
        if _is_link(st):
            planner.skip(provider, candidate, 'symlink_not_removed')
            continue
        if st.st_dev != planner.root_dev:
            planner.error('mount_point_skipped')
            continue
        planner.add_candidate(
            CleanupCandidate(
                category=category,
                provider=provider,
                kind='tool_cache',
                reason=reason,
                path=candidate,
                root=home,
                stat_result=st,
            )
        )


def _plan_agent_crash_logs(planner: _Planner, agent_dir: Path, *, now: float) -> None:
    pr_state, pr_st = _step_subdir(agent_dir, 'provider-runtime', expected_dev=planner.root_dev)
    if pr_state == 'symlink':
        planner.skip('agent', agent_dir / 'provider-runtime', 'path_out_of_bounds')
        return
    if pr_state == 'mount':
        planner.error('mount_point_skipped')
        return
    if pr_state == 'error':
        planner.error(str(pr_st))
        return
    if pr_state != 'ok' or not isinstance(pr_st, os.stat_result):
        return

    provider_runtime_dir = agent_dir / 'provider-runtime'
    runtimes = _list_entries(planner, provider_runtime_dir, pr_st, limit=MAX_RUNTIMES_PER_AGENT)
    for rt_name, rt_st in runtimes:
        if planner.errors:
            break
        runtime_dir = provider_runtime_dir / rt_name
        if _is_link(rt_st):
            planner.skip(rt_name, runtime_dir, 'path_out_of_bounds')
            continue
        if not stat.S_ISDIR(rt_st.st_mode):
            continue
        if rt_st.st_dev != planner.root_dev:
            planner.error('mount_point_skipped')
            continue

        entries = _list_entries(planner, runtime_dir, rt_st, limit=MAX_CANDIDATES)
        log_stats: dict[Path, os.stat_result] = {}
        for entry_name, entry_st in entries:
            if not _is_pane_crash_log_name(entry_name):
                continue
            log_path = runtime_dir / entry_name
            if _is_link(entry_st):
                planner.skip(rt_name, log_path, 'symlink_not_removed')
                continue
            if entry_st.st_dev != planner.root_dev:
                planner.error('mount_point_skipped')
                continue
            if not stat.S_ISREG(entry_st.st_mode):
                continue
            log_stats[log_path] = entry_st

        for log_path in select_prunable_pane_crash_logs(log_stats, now=now):
            planner.add_candidate(
                CleanupCandidate(
                    category='pane_crash_log',
                    provider=rt_name,
                    kind='crash_log',
                    reason='old_pane_crash_log',
                    path=log_path,
                    root=runtime_dir,
                    stat_result=log_stats[log_path],
                )
            )
            reason_path = log_path.with_suffix('.reason.json')
            try:
                reason_st = os.lstat(reason_path)
            except OSError as exc:
                if exc.errno not in _VANISHED_ERRNOS:
                    planner.scan_error(exc)
                continue
            if _is_link(reason_st):
                planner.skip(rt_name, reason_path, 'symlink_not_removed')
                continue
            if reason_st.st_dev != planner.root_dev:
                planner.error('mount_point_skipped')
                continue
            if stat.S_ISREG(reason_st.st_mode):
                planner.add_candidate(
                    CleanupCandidate(
                        category='pane_crash_log',
                        provider=rt_name,
                        kind='crash_reason',
                        reason='old_pane_crash_reason',
                        path=reason_path,
                        root=runtime_dir,
                        stat_result=reason_st,
                    )
                )


def _plan_shared_cache(
    planner: _Planner,
    shared_cache_dir: Path,
    *,
    claude_cache_referenced: bool,
    claude_cache_ref_unknown: bool,
) -> None:
    for provider in LEGACY_PROJECT_CACHE_PROVIDERS:
        cache_dir = shared_cache_dir / provider
        try:
            st = os.lstat(cache_dir)
        except OSError as exc:
            if exc.errno not in _VANISHED_ERRNOS:
                planner.scan_error(exc)
            continue
        if _is_link(st):
            planner.skip(provider, cache_dir, 'symlink_not_removed')
            continue
        if st.st_dev != planner.root_dev:
            planner.error('mount_point_skipped')
            continue
        if provider == 'claude' and (claude_cache_referenced or claude_cache_ref_unknown):
            planner.skip('claude', cache_dir, 'legacy_cache_still_referenced')
            continue
        planner.add_candidate(
            CleanupCandidate(
                category='legacy_project_cache',
                provider=provider,
                kind='legacy_project_cache',
                reason='legacy_project_provider_cache',
                path=cache_dir,
                root=shared_cache_dir,
                stat_result=st,
            )
        )


class _PreviewScan:
    """Bounded streaming candidate and hard-link accounting."""

    def __init__(self, *, blocks_supported: bool, root_dev: int, errors: dict[str, int]) -> None:
        self.blocks_supported = blocks_supported
        self.root_dev = root_dev
        self.errors = errors
        self.skipped: dict[str, int] = {}
        self.candidate_count = 0
        self.logical_bytes = 0
        self.direct_reclaimable_bytes = 0
        # category -> [candidate_count, logical_bytes, direct_reclaimable_bytes]
        self.by_category: dict[str, list[int]] = {}
        # (dev, ino) -> [max_nlink, allocated_bytes, seen_count, category_or_shared]
        self.multi_links: dict[tuple[int, int], list[object]] = {}
        self.directories: set[tuple[int, int]] = set()

    def error(self, reason: str) -> None:
        _record_count(self.errors, reason)

    def scan_error(self, exc: OSError) -> None:
        self.error(_error_reason(exc))

    def skip(self, reason: str) -> None:
        _record_count(self.skipped, reason)

    def has_fatal_error(self) -> bool:
        return any(reason != 'allocated_blocks_unsupported' for reason in self.errors)

    def mark_blocks_unsupported(self) -> None:
        if self.blocks_supported:
            self.blocks_supported = False
            self.error('allocated_blocks_unsupported')

    def allocated_of(self, st: os.stat_result) -> int:
        if not self.blocks_supported:
            return 0
        value = _allocated(st)
        if value is None:
            self.mark_blocks_unsupported()
            return 0
        return value

    def _category_slot(self, category: str) -> list[int]:
        slot = self.by_category.get(category)
        if slot is None:
            slot = self.by_category[category] = [0, 0, 0]
        return slot

    def _reserve_candidate(self, category: str) -> bool:
        if self.candidate_count >= MAX_CANDIDATES:
            self.error('candidate_budget_exceeded')
            return False
        self.candidate_count += 1
        self._category_slot(category)[0] += 1
        return True

    def _record_non_dir(self, category: str, st: os.stat_result) -> bool:
        if st.st_dev != self.root_dev:
            self.error('mount_point_skipped')
            return False
        size = int(st.st_size)
        self.logical_bytes += size
        slot = self._category_slot(category)
        slot[1] += size

        if not self.blocks_supported:
            return True
        alloc = self.allocated_of(st)
        if not self.blocks_supported:
            return True

        nlink = int(st.st_nlink)
        if nlink == 1:
            self.direct_reclaimable_bytes += alloc
            slot[2] += alloc
            return True
        if nlink < 1:
            return True

        identity = (st.st_dev, st.st_ino)
        state = self.multi_links.get(identity)
        if state is None:
            if len(self.multi_links) >= MAX_TRACKED_LINKS:
                self.error('identity_budget_exceeded')
                return False
            self.multi_links[identity] = [nlink, alloc, 1, category]
            return True

        if nlink > int(state[0]):
            state[0] = nlink
        state[2] = int(state[2]) + 1
        if state[3] is not _SHARED_CATEGORY and state[3] != category:
            state[3] = _SHARED_CATEGORY
        return True

    def _claim_directory(self, st: os.stat_result) -> tuple[bool, bool]:
        """Return ``(should_descend, ok)``."""
        identity = (st.st_dev, st.st_ino)
        if identity in self.directories:
            return False, True
        if len(self.directories) >= MAX_TRACKED_DIRECTORIES:
            self.error('directory_budget_exceeded')
            return False, False
        self.directories.add(identity)
        return True, True

    def measure_link_candidate(
        self,
        category: str,
        primary: tuple[Path, os.stat_result],
        *,
        extra_entries: tuple[tuple[Path, os.stat_result], ...],
    ) -> None:
        if not self._reserve_candidate(category):
            return
        if not self._record_non_dir(category, primary[1]):
            return
        for _, st in extra_entries:
            if not self._record_non_dir(category, st):
                return

    def measure_candidate(self, category: str, path: Path, root_st: os.stat_result) -> None:
        if root_st.st_dev != self.root_dev:
            self.error('mount_point_skipped')
            return
        if not self._reserve_candidate(category):
            return
        if not stat.S_ISDIR(root_st.st_mode):
            self._record_non_dir(category, root_st)
            return
        should_descend, ok = self._claim_directory(root_st)
        if not ok or not should_descend:
            return

        try:
            root_entries = _Directory(str(path), root_st)
        except OSError as exc:
            self.scan_error(exc)
            return

        stack: list[tuple[_Directory, str, int]] = [(root_entries, str(path), 0)]
        try:
            while stack:
                entries, current_dir, depth = stack[-1]
                try:
                    entry = next(entries.entries)
                except StopIteration:
                    entries.close()
                    stack.pop()
                    continue
                except OSError as exc:
                    self.scan_error(exc)
                    return
                try:
                    entry_st = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    self.scan_error(exc)
                    return

                if entry_st.st_dev != self.root_dev:
                    self.error('mount_point_skipped')
                    return

                if stat.S_ISDIR(entry_st.st_mode) and not _is_link(entry_st):
                    if depth >= MAX_DEPTH:
                        self.error('max_depth_exceeded')
                        return
                    should_descend, ok = self._claim_directory(entry_st)
                    if not ok:
                        return
                    if not should_descend:
                        continue
                    child_path = os.path.join(current_dir, entry.name)
                    try:
                        sub_entries = _Directory(child_path, entry_st, entries.fd)
                    except OSError as exc:
                        self.scan_error(exc)
                        return
                    stack.append((sub_entries, child_path, depth + 1))
                    continue

                if not self._record_non_dir(category, entry_st):
                    return
        finally:
            for entries, _, _ in stack:
                entries.close()


def _blocked_report(*, observed_at: str, errors: dict[str, int]) -> dict[str, object]:
    unsupported = 'platform_unsupported' in errors or 'allocated_blocks_unsupported' in errors
    return {
        'schema_version': SCHEMA_VERSION,
        'report': REPORT,
        'observed_at': observed_at,
        'scope': SCOPE,
        'coverage': 'unsupported' if unsupported else 'partial',
        'errors_by_reason': dict(sorted(errors.items())),
        'blocked': True,
        'candidate_count': None,
        'logical_bytes': None,
        'estimated_reclaimable_bytes': None,
        'by_category': {},
        'skipped_by_reason': {},
    }


def _report(scan: _PreviewScan, *, observed_at: str) -> dict[str, object]:
    if scan.has_fatal_error():
        return _blocked_report(observed_at=observed_at, errors=scan.errors)

    total_reclaimable = scan.direct_reclaimable_bytes
    if scan.blocks_supported:
        for req_nlink, alloc, seen_count, owner_cat in scan.multi_links.values():
            if int(seen_count) < int(req_nlink):
                continue
            alloc_bytes = int(alloc)
            total_reclaimable += alloc_bytes
            if owner_cat is not _SHARED_CATEGORY:
                scan.by_category[str(owner_cat)][2] += alloc_bytes

    by_category: dict[str, dict[str, int | None]] = {}
    for key, (count, logical, reclaimable) in sorted(scan.by_category.items()):
        if count <= 0:
            continue
        by_category[key] = {
            'candidate_count': count,
            'logical_bytes': logical,
            'estimated_reclaimable_bytes': reclaimable if scan.blocks_supported else None,
        }

    return {
        'schema_version': SCHEMA_VERSION,
        'report': REPORT,
        'observed_at': observed_at,
        'scope': SCOPE,
        'coverage': 'unsupported' if not scan.blocks_supported else 'complete',
        'errors_by_reason': dict(sorted(scan.errors.items())),
        'blocked': False,
        'candidate_count': scan.candidate_count,
        'logical_bytes': scan.logical_bytes,
        'estimated_reclaimable_bytes': total_reclaimable if scan.blocks_supported else None,
        'by_category': by_category,
        'skipped_by_reason': dict(sorted(scan.skipped.items())),
    }


def _matching_projection_marker_stat(
    marker: Path,
    *,
    expected_source: str,
    planner: _Planner,
) -> os.stat_result | None:
    try:
        st = os.lstat(marker)
    except OSError as exc:
        if exc.errno not in _VANISHED_ERRNOS:
            planner.scan_error(exc)
        return None
    if st.st_dev != planner.root_dev:
        planner.error('mount_point_skipped')
        return None
    if (
        _is_link(st)
        or not stat.S_ISREG(st.st_mode)
        or st.st_nlink != 1
        or st.st_size > _MAX_MARKER_BYTES
    ):
        return None
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(marker, flags)
    except OSError as exc:
        planner.scan_error(exc)
        return None
    try:
        fst = os.fstat(fd)
        if fst.st_dev != planner.root_dev:
            planner.error('mount_point_skipped')
            return None
        if (
            not stat.S_ISREG(fst.st_mode)
            or not os.path.samestat(st, fst)
            or fst.st_nlink != 1
            or fst.st_size > _MAX_MARKER_BYTES
        ):
            return None
        with os.fdopen(fd, 'rb', closefd=False) as handle:
            raw = handle.read(_MAX_MARKER_BYTES + 1)
    except OSError as exc:
        planner.scan_error(exc)
        return None
    finally:
        os.close(fd)
    if len(raw) > _MAX_MARKER_BYTES:
        return None
    try:
        payload = json.loads(raw.decode('utf-8'))
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get('record_type') != _PROJECTION_RECORD_TYPE:
        return None
    if str(payload.get('label') or '') != _PROJECTION_LABEL:
        return None
    source = payload.get('source')
    if not isinstance(source, str) or not source.strip():
        return None
    if _lexical_normpath(Path(source)) != expected_source:
        return None
    return fst


def _is_pane_crash_log_name(name: str) -> bool:
    return (
        len(name) >= len(_CRASH_LOG_PREFIX) + len(_CRASH_LOG_SUFFIX)
        and name.startswith(_CRASH_LOG_PREFIX)
        and name.endswith(_CRASH_LOG_SUFFIX)
    )


def _lexical_normpath(path: Path | str) -> str:
    return os.path.normpath(os.path.normcase(str(path)))


def _lexical_symlink_target(link_path: Path, raw_target: str) -> str:
    if os.path.isabs(raw_target):
        return _lexical_normpath(raw_target)
    return _lexical_normpath(os.path.join(str(link_path.parent), raw_target))


def _lexical_is_within(path: str, root: str) -> bool:
    try:
        Path(path).relative_to(Path(root))
        return True
    except ValueError:
        return False


def _allocated(st: os.stat_result) -> int | None:
    blocks = getattr(st, 'st_blocks', None)
    if isinstance(blocks, bool) or not isinstance(blocks, int) or blocks < 0:
        return None
    return blocks * _BLOCK_UNIT


def _is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or getattr(st, 'st_reparse_tag', 0) == _MOUNT_POINT_REPARSE_TAG


def _error_reason(exc: OSError) -> str:
    if exc.errno in _VANISHED_ERRNOS:
        return 'vanished'
    if exc.errno in _PERMISSION_ERRNOS:
        return 'permission_denied'
    return 'io_error'


def _record_count(bucket: dict[str, int], reason: str, delta: int = 1) -> None:
    bucket[reason] = bucket.get(reason, 0) + delta
