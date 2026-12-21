"""Read-only allocated-bytes inventory for one or more resolved projects (``storage_allocated``).

Each storage root is streamed directory by directory with ``lstat`` semantics:
no file body is opened, no link target is resolved, and nothing is written.
Single-link files leave no state behind; identity is retained only for
multi-link objects and directories under fixed caps so memory stays bounded.

Accounting
----------
``logical_bytes`` / ``file_count``
    Counted per non-directory path: every hard link contributes its own size.
``allocated_bytes``
    Counted once per physical object ``(st_dev, st_ino)`` as ``st_blocks * 512``.
    Directory blocks (including roots) are included and also reported separately
    in ``directory_bytes``; symlinks contribute only their own lstat blocks.
``by_class`` / ``by_agent`` / ``by_provider``
    ``logical_bytes`` and ``file_count`` remain with each path's bucket.
    Within each view, a multi-link object spanning different buckets in that
    view has its allocated bytes moved to ``shared`` so traversal order never
    determines attribution; top-level ``shared_bytes`` counts every object that
    crosses buckets in any view once. Files under ``workspaces/<agent>/`` are
    attributed to that agent (excluding ``groups`` and ``workgroups``).

Coverage
--------
``complete``
    Every root was scanned and every entry measured with no errors.
``partial``
    Some scope was skipped or could not be verified (missing/unreadable/linked
    root, permission error, vanished entry, mount point, depth/identity budget,
    or project-resolution error). When no root could be scanned, all
    totals are ``null`` rather than ``0``.
``unsupported``
    The platform exposes no ``st_blocks``; every allocated field is ``null``.
``errors_by_reason`` contains sanitized reason codes and counts, never paths.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import os
import re
import stat
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from provider_core.registry_runtime.builtin_backends import CORE_PROVIDER_NAMES, OPTIONAL_PROVIDER_NAMES
from storage_classification.models import StorageClass
from storage_classification.service import classify_relative_path

if TYPE_CHECKING:
    from .discovery import ResourceProject
    from .scope import ProjectScope

SCHEMA_VERSION = 1
MULTI_SCHEMA_VERSION = 2
REPORT = 'storage_allocated'
SCOPE = 'project'
MULTI_SCOPE = 'projects'
GLOBAL_SCOPE = 'global'
SHARED = 'shared'
GLOBAL = 'global'

# Retained identity for multi-link objects and directories is capped so memory
# does not scale with file count; hitting a cap degrades coverage to ``partial``.
MAX_TRACKED_LINKS = 100_000
MAX_TRACKED_DIRECTORIES = 250_000
MAX_AGENT_BUCKETS = 4096
MAX_DEPTH = 256

_BLOCK_UNIT = 512
_MOUNT_POINT_REPARSE_TAG = 0xA0000003  # Windows junction
_WORKSPACES_PREFIX = 'workspaces/'
_NON_AGENT_WORKSPACE_DIRS = frozenset({'groups', 'workgroups'})
_VANISHED_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR})
_PERMISSION_ERRNOS = frozenset({errno.EACCES, errno.EPERM})
_SHARED_OWNER = object()
_AGENT = re.compile(r'[a-z0-9][a-z0-9._-]{0,63}')
_SAFE_KEY_RE = re.compile(r'[a-z][a-z0-9_]{0,79}')
_PROVIDERS = frozenset(CORE_PROVIDER_NAMES + OPTIONAL_PROVIDER_NAMES)
_FD_SCAN = (os.open in os.supports_dir_fd and os.scandir in os.supports_fd
            and hasattr(os, 'O_NOFOLLOW') and hasattr(os, 'O_DIRECTORY'))

__all__ = ['scan_allocated', 'scan_allocated_many']


@dataclass(slots=True)
class _RootEntry:
    path: str
    kind: str
    stat: os.stat_result
    project_bucket: str | None
    global_bucket: str | None
    is_global: bool


def scan_allocated(project: ResourceProject) -> dict[str, object]:
    """Measure allocated and logical bytes of ``project.roots`` strictly read-only."""
    roots, initial_errors = _validated_scope(project)
    scan = _Scan(blocks_supported=_blocks_supported())
    scan.errors.update(initial_errors)
    if not scan.blocks_supported:
        scan.error('allocated_blocks_unsupported')

    scannable: list[tuple[str, str, os.stat_result]] = []
    identities: set[tuple[int, int]] = set()
    for kind, path in roots:
        failure, root_stat = _root_status(path)
        if failure is not None or root_stat is None:
            scan.error(failure or 'io_error')
            continue
        identity = (root_stat.st_dev, root_stat.st_ino)
        if identity in identities:
            continue  # same physical root listed more than once
        identities.add(identity)
        scannable.append((kind, path, root_stat))

    for kind, path, root_stat in scannable:
        root_id = (root_stat.st_dev, root_stat.st_ino)
        excluded_ids = {
            (other_stat.st_dev, other_stat.st_ino)
            for _, _, other_stat in scannable
            if (other_stat.st_dev, other_stat.st_ino) != root_id
        }
        _scan_root(scan, path, kind, root_stat, excluded_ids=excluded_ids)
    return _report(scan)


def scan_allocated_many(
    scope: ProjectScope | None = None,
    *,
    include_global: bool = False,
) -> dict[str, object]:
    """Measure allocated and logical bytes across explicit projects and optional global roots."""
    use_global = bool(include_global)
    projects, initial_errors, report_scope = _validated_many_scope(scope, include_global=use_global)
    scan = _Scan(blocks_supported=_blocks_supported(), track_projects=True)
    scan.merge_errors(initial_errors)
    if not scan.blocks_supported:
        scan.error('allocated_blocks_unsupported')

    global_entries: list[tuple[str, str]] = []
    if use_global:
        from . import global_roots

        global_entries, global_errors = _validated_global_roots(global_roots.discover_global_roots())
        scan.merge_errors(global_errors)

    candidates: list[tuple[str, str | None, str, str, bool]] = []
    for project_key, roots in projects:
        for kind, path in roots:
            candidates.append((project_key, None, kind, path, False))
    for global_key, path in global_entries:
        candidates.append((GLOBAL, global_key, GLOBAL, path, True))

    by_identity: dict[tuple[int, int], list[_RootEntry]] = {}
    for project_bucket, global_bucket, kind, path, is_global in candidates:
        failure, root_stat = _root_status(path)
        if failure is not None or root_stat is None:
            scan.error(failure or 'io_error')
            continue
        identity = (root_stat.st_dev, root_stat.st_ino)
        by_identity.setdefault(identity, []).append(
            _RootEntry(
                path=path,
                kind=kind,
                stat=root_stat,
                project_bucket=project_bucket,
                global_bucket=global_bucket,
                is_global=is_global,
            )
        )

    all_root_ids = set(by_identity)
    for group in by_identity.values():
        project_owners = {item.project_bucket for item in group}
        global_owners = {item.global_bucket for item in group}
        project_bucket = SHARED if len(project_owners) > 1 else next(iter(project_owners))
        if global_owners == {None}:
            global_bucket = None
        elif len(global_owners) == 1:
            global_bucket = next(iter(global_owners))
        else:
            global_bucket = SHARED
        project_kinds = sorted(item.kind for item in group if not item.is_global)
        is_global = not project_kinds
        kind = GLOBAL if is_global else project_kinds[0]
        chosen = min(group, key=lambda item: item.path)
        _scan_root(
            scan,
            chosen.path,
            kind,
            chosen.stat,
            excluded_ids=all_root_ids,
            project_bucket=project_bucket,
            global_bucket=global_bucket,
            is_global=is_global,
        )
    return _report_many(scan, scope=report_scope)


def _validated_scope(project: object) -> tuple[list[tuple[str, str]], dict[str, int]]:
    project_root = getattr(project, 'project_root', None)
    _validated_abs_path(project_root)

    roots = getattr(project, 'roots', None)
    if not isinstance(roots, (list, tuple)) or not roots:
        raise ValueError('invalid_project_scope')
    validated: list[tuple[str, str]] = []
    for root in roots:
        try:
            kind, path = root
        except (TypeError, ValueError):
            raise ValueError('invalid_project_scope') from None
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError('invalid_project_scope')
        validated.append((kind, _validated_abs_path(path)))

    errors = _validated_errors(getattr(project, 'errors_by_reason', None))
    return validated, errors


def _validated_errors(raw_errors: object, *, error_code: str = 'invalid_project_scope') -> dict[str, int]:
    errors: dict[str, int] = {}
    if raw_errors is None:
        return errors
    if not isinstance(raw_errors, Mapping):
        raise ValueError(error_code)
    for reason, count in raw_errors.items():
        if (
            not isinstance(reason, str)
            or not _SAFE_KEY_RE.fullmatch(reason)
            or isinstance(count, bool)
            or not isinstance(count, int)
            or count < 0
        ):
            raise ValueError(error_code)
        if count > 0:
            errors[reason] = errors.get(reason, 0) + count
    return errors


def _validated_many_scope(
    scope: object,
    *,
    include_global: bool,
) -> tuple[list[tuple[str, list[tuple[str, str]]]], dict[str, int], str]:
    if scope is None:
        if not include_global:
            raise ValueError('invalid_project_scope')
        return [], {}, GLOBAL_SCOPE

    raw_projects = getattr(scope, 'projects', None)
    if not isinstance(raw_projects, Mapping):
        raise ValueError('invalid_project_scope')
    errors = _validated_errors(getattr(scope, 'errors_by_reason', None))
    has_scope_errors = bool(errors)

    validated_projects: list[tuple[str, list[tuple[str, str]]]] = []
    for project_key, project in raw_projects.items():
        if (
            not isinstance(project_key, str)
            or not _SAFE_KEY_RE.fullmatch(project_key)
            or project_key in {SHARED, GLOBAL}
        ):
            raise ValueError('invalid_project_scope')
        roots, project_errors = _validated_scope(project)
        for reason, count in project_errors.items():
            errors[reason] = errors.get(reason, 0) + count
        validated_projects.append((project_key, roots))

    if not validated_projects and not has_scope_errors and not include_global:
        raise ValueError('invalid_project_scope')

    report_scope = GLOBAL_SCOPE if include_global and not validated_projects and not has_scope_errors else MULTI_SCOPE
    return validated_projects, errors, report_scope


def _validated_global_roots(result: object) -> tuple[list[tuple[str, str]], dict[str, int]]:
    try:
        raw_roots, raw_errors = result  # type: ignore[misc]
    except (TypeError, ValueError):
        raise ValueError('invalid_global_roots') from None
    if not isinstance(raw_roots, Mapping):
        raise ValueError('invalid_global_roots')
    validated: list[tuple[str, str]] = []
    for key, path in raw_roots.items():
        if not isinstance(key, str) or not _SAFE_KEY_RE.fullmatch(key) or key == SHARED:
            raise ValueError('invalid_global_roots')
        try:
            normalized = _validated_abs_path(path)
        except ValueError:
            raise ValueError('invalid_global_roots') from None
        validated.append((key, normalized))
    errors = _validated_errors(raw_errors, error_code='invalid_global_roots')
    return validated, errors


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


class _Directory:
    """Pin the directory for both DirEntry.stat and relative child opens."""

    def __init__(self, path: str, expected: os.stat_result, parent_fd: int | None = None) -> None:
        self.fd = None
        if not _FD_SCAN:
            current = os.lstat(path)
            if _is_link(current) or not os.path.samestat(expected, current):
                raise OSError(errno.ENOTDIR, 'directory_changed')
            self.entries = os.scandir(path)
            return

        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        # Walk the absolute root without following any intermediate symlink.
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


def _scan_root(
    scan: _Scan,
    path: str,
    kind: str,
    root_stat: os.stat_result,
    *,
    excluded_ids: set[tuple[int, int]],
    project_bucket: str | None = None,
    global_bucket: str | None = None,
    is_global: bool = False,
) -> None:
    try:
        root_entries = _Directory(path, root_stat)
    except OSError as exc:
        scan.scan_error(exc)
        return

    if not scan.count_directory(root_stat):
        root_entries.close()
        return
    scan.scanned_roots += 1
    if project_bucket is not None:
        _bucket_slot(scan.by_project, project_bucket)
    if global_bucket is not None:
        _bucket_slot(scan.by_global, global_bucket)
    device = root_stat.st_dev
    stack = [(root_entries, '', 0)]
    try:
        while stack:
            entries, relative_dir, depth = stack[-1]
            try:
                entry = next(entries.entries)
            except StopIteration:
                entries.close()
                stack.pop()
                continue
            except OSError as exc:
                scan.scan_error(exc)
                entries.close()
                stack.pop()
                continue
            try:
                entry_stat = entry.stat(follow_symlinks=False)
            except OSError as exc:
                scan.scan_error(exc)
                continue
            if stat.S_ISDIR(entry_stat.st_mode) and not _is_link(entry_stat):
                entry_id = (entry_stat.st_dev, entry_stat.st_ino)
                if entry_id in excluded_ids:
                    continue
                if entry_stat.st_dev != device:
                    scan.error('mount_point_skipped')
                    continue
                if depth >= MAX_DEPTH:
                    scan.error('max_depth_exceeded')
                    continue
                if not scan.count_directory(entry_stat):
                    continue  # directory alias already counted
                relative = f'{relative_dir}/{entry.name}' if relative_dir else entry.name
                try:
                    sub_entries = _Directory(os.path.join(path, relative), entry_stat, entries.fd)
                except OSError as exc:
                    scan.scan_error(exc)
                    continue
                stack.append((sub_entries, relative, depth + 1))
                continue

            if entry_stat.st_dev != device:
                scan.error('mount_point_skipped')
                continue
            allocated = scan.allocated_of(entry_stat)
            identity = (
                (entry_stat.st_dev, entry_stat.st_ino)
                if scan.blocks_supported and entry_stat.st_nlink > 1
                else None
            )
            if is_global:
                storage_class, agent, provider = GLOBAL, None, None
            else:
                storage_class, agent, provider = _bucket(entry.name, relative_dir, kind)
                if agent is not None and project_bucket is not None:
                    agent = f'{project_bucket}:{agent}'
            scan.add_path(
                storage_class,
                agent,
                provider,
                int(entry_stat.st_size),
                allocated,
                identity,
                project_bucket=project_bucket,
                global_bucket=global_bucket,
            )
    finally:
        for entries, _, _ in stack:
            entries.close()


def _bucket(name: str, relative_dir: str, kind: str) -> tuple[str, str | None, str | None]:
    relative_path = f'{relative_dir}/{name}' if relative_dir else name
    entry = classify_relative_path(relative_path, root_kind=kind)
    provider = entry.provider if entry.provider in _PROVIDERS else None
    agent = None
    if relative_path.startswith(('agents/', 'provider-profiles/')):
        agent = entry.agent
    elif relative_path.startswith(_WORKSPACES_PREFIX):
        parts = relative_path.split('/', 2)
        if len(parts) == 3 and parts[1] not in _NON_AGENT_WORKSPACE_DIRS:
            agent = parts[1]
    elif provider and not relative_dir and name.startswith(f'.{provider}-') and name.endswith('-session'):
        agent = name[len(provider) + 2:-len('-session')]
    if agent is not None and (agent == SHARED or not _AGENT.fullmatch(agent)):
        agent = None
    return entry.storage_class.value, agent, provider


_Key = TypeVar('_Key')
_CacheKey = tuple[str, str | None, str | None]
_CACHE = StorageClass.REBUILDABLE_CACHE.value


def _bucket_slot(view: dict[_Key, list[int]], key: _Key) -> list[int]:
    slot = view.get(key)
    if slot is None:
        slot = view[key] = [0, 0, 0]  # [logical_bytes, allocated_bytes, file_count]
    return slot


class _Scan:
    """Streaming accumulators with per-dimension cross-bucket hard-link sharing."""

    def __init__(self, *, blocks_supported: bool, track_projects: bool = False) -> None:
        self.blocks_supported = blocks_supported
        self.track_projects = track_projects
        self.errors: dict[str, int] = {}
        self.scanned_roots = 0
        self.logical_bytes = 0
        self.file_count = 0
        self.file_allocated_bytes = 0
        self.directory_bytes = 0
        self.shared_bytes = 0
        self.by_class: dict[str, list[int]] = {}
        self.by_agent: dict[str, list[int]] = {}
        self.by_provider: dict[str, list[int]] = {}
        self.by_project: dict[str, list[int]] = {}
        self.by_global: dict[str, list[int]] = {}
        self.cache: dict[_CacheKey, list[int]] = {}
        # (dev, ino) -> [allocated, class_owner, agent_owner, provider_owner,
        #                project_owner, global_owner, is_shared]
        self.links: dict[tuple[int, int], list[object]] = {}
        self.directories: set[tuple[int, int]] = set()

    def error(self, reason: str) -> None:
        self.errors[reason] = self.errors.get(reason, 0) + 1

    def merge_errors(self, errors: Mapping[str, int]) -> None:
        for reason, count in errors.items():
            if count > 0:
                self.errors[reason] = self.errors.get(reason, 0) + count

    def scan_error(self, exc: OSError) -> None:
        self.error(_error_reason(exc))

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

    def count_directory(self, st: os.stat_result) -> bool:
        """Count directory blocks once per physical directory; ``False`` marks an alias."""
        identity = (st.st_dev, st.st_ino)
        if identity in self.directories:
            return False
        if len(self.directories) >= MAX_TRACKED_DIRECTORIES:
            self.error('directory_budget_exceeded')
            return False
        self.directories.add(identity)
        self.directory_bytes += self.allocated_of(st)
        return True

    def add_path(
        self,
        storage_class: str,
        agent: str | None,
        provider: str | None,
        size: int,
        allocated: int,
        identity: tuple[int, int] | None,
        *,
        project_bucket: str | None = None,
        global_bucket: str | None = None,
    ) -> None:
        self.logical_bytes += size
        self.file_count += 1
        class_slot = _bucket_slot(self.by_class, storage_class)
        class_slot[0] += size
        class_slot[2] += 1
        if agent is not None and len(self.by_agent) >= MAX_AGENT_BUCKETS and agent not in self.by_agent:
            self.error('agent_budget_exceeded')
            agent = None
        if storage_class == _CACHE:
            # Paths count immediately. Linked blocks wait for the final owners.
            slot = _bucket_slot(self.cache, (project_bucket or SCOPE, agent, provider))
            slot[0] += size
            slot[2] += 1
            if identity is None and self.blocks_supported:
                slot[1] += allocated
        agent_slot = _bucket_slot(self.by_agent, agent) if agent is not None else None
        if agent_slot is not None:
            agent_slot[0] += size
            agent_slot[2] += 1
        provider_slot = _bucket_slot(self.by_provider, provider) if provider is not None else None
        if provider_slot is not None:
            provider_slot[0] += size
            provider_slot[2] += 1
        project_slot = _bucket_slot(self.by_project, project_bucket) if project_bucket is not None else None
        if project_slot is not None:
            project_slot[0] += size
            project_slot[2] += 1
        global_slot = _bucket_slot(self.by_global, global_bucket) if global_bucket is not None else None
        if global_slot is not None:
            global_slot[0] += size
            global_slot[2] += 1

        if not self.blocks_supported:
            return

        initially_shared = project_bucket == SHARED or global_bucket == SHARED
        if identity is None:
            self.file_allocated_bytes += allocated
            class_slot[1] += allocated
            if agent_slot is not None:
                agent_slot[1] += allocated
            if provider_slot is not None:
                provider_slot[1] += allocated
            if project_slot is not None:
                project_slot[1] += allocated
            if global_slot is not None:
                global_slot[1] += allocated
            if initially_shared:
                self.shared_bytes += allocated
            return

        state = self.links.get(identity)
        if state is None:
            if len(self.links) >= MAX_TRACKED_LINKS:
                self.error('identity_budget_exceeded')
                return
            project_owner: object = _SHARED_OWNER if project_bucket == SHARED else project_bucket
            global_owner: object = _SHARED_OWNER if global_bucket == SHARED else global_bucket
            self.links[identity] = [
                allocated,
                storage_class,
                agent,
                provider,
                project_owner,
                global_owner,
                initially_shared,
            ]
            self.file_allocated_bytes += allocated
            class_slot[1] += allocated
            if agent_slot is not None:
                agent_slot[1] += allocated
            if provider_slot is not None:
                provider_slot[1] += allocated
            if project_slot is not None:
                project_slot[1] += allocated
            if global_slot is not None:
                global_slot[1] += allocated
            if initially_shared:
                self.shared_bytes += allocated
            return

        orig_alloc = int(state[0])
        crossed = False
        if state[1] is not _SHARED_OWNER and state[1] != storage_class:
            self.by_class[str(state[1])][1] -= orig_alloc
            _bucket_slot(self.by_class, SHARED)[1] += orig_alloc
            state[1] = _SHARED_OWNER
            crossed = True
        if state[2] is not _SHARED_OWNER and state[2] != agent:
            if state[2] is not None:
                self.by_agent[str(state[2])][1] -= orig_alloc
            _bucket_slot(self.by_agent, SHARED)[1] += orig_alloc
            state[2] = _SHARED_OWNER
            crossed = True
        if state[3] is not _SHARED_OWNER and state[3] != provider:
            if state[3] is not None:
                self.by_provider[str(state[3])][1] -= orig_alloc
            _bucket_slot(self.by_provider, SHARED)[1] += orig_alloc
            state[3] = _SHARED_OWNER
            crossed = True
        if self.track_projects:
            if state[4] is not _SHARED_OWNER and state[4] != project_bucket:
                if state[4] is not None:
                    self.by_project[str(state[4])][1] -= orig_alloc
                _bucket_slot(self.by_project, SHARED)[1] += orig_alloc
                state[4] = _SHARED_OWNER
                crossed = True
            if state[5] is not _SHARED_OWNER and state[5] != global_bucket:
                if state[5] is not None:
                    self.by_global[str(state[5])][1] -= orig_alloc
                _bucket_slot(self.by_global, SHARED)[1] += orig_alloc
                state[5] = _SHARED_OWNER
                crossed = True
        if crossed and not state[6]:
            state[6] = True
            self.shared_bytes += orig_alloc


def _report(scan: _Scan) -> dict[str, object]:
    return _build_report(scan, schema_version=SCHEMA_VERSION, scope=SCOPE, include_many=False)


def _report_many(scan: _Scan, *, scope: str) -> dict[str, object]:
    return _build_report(scan, schema_version=MULTI_SCHEMA_VERSION, scope=scope, include_many=True)


def _build_report(
    scan: _Scan,
    *,
    schema_version: int,
    scope: str,
    include_many: bool,
) -> dict[str, object]:
    has_allocated = scan.blocks_supported and scan.scanned_roots > 0
    if not scan.blocks_supported:
        coverage = 'unsupported'
    elif scan.errors or scan.scanned_roots == 0:
        coverage = 'partial'
    else:
        coverage = 'complete'
    payload: dict[str, object] = {
        'schema_version': schema_version,
        'report': REPORT,
        'observed_at': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'scope': scope,
        'coverage': coverage,
        'errors_by_reason': dict(sorted(scan.errors.items())),
        'logical_bytes': scan.logical_bytes if scan.scanned_roots else None,
        'allocated_bytes': (scan.file_allocated_bytes + scan.directory_bytes) if has_allocated else None,
        'directory_bytes': scan.directory_bytes if has_allocated else None,
        'shared_bytes': scan.shared_bytes if has_allocated else None,
        'file_count': scan.file_count if scan.scanned_roots else None,
    }
    if include_many:
        payload['by_project'] = _view(scan.by_project, has_allocated)
        payload['by_global'] = _view(scan.by_global, has_allocated)
    payload['by_agent'] = _view(scan.by_agent, has_allocated)
    payload['by_class'] = _view(scan.by_class, has_allocated)
    payload['by_provider'] = _view(scan.by_provider, has_allocated)
    payload['rebuildable_cache'] = _finish_cache_rows(scan, has_allocated)
    return payload


def _finish_cache_rows(scan: _Scan, has_allocated: bool) -> list[dict[str, object]]:
    """Finalize linked blocks once, after the last root has been scanned."""
    if not scan.cache:
        return []
    # The existing inode table already resolves cross-class and cross-owner
    # links. Only blocks still exclusively in the cache class belong here.
    if has_allocated:
        for blocks, category, agent, provider, project, _, _ in scan.links.values():
            if category != _CACHE or not blocks:
                continue
            label = SCOPE if project is None else project if isinstance(project, str) else SHARED
            key = (label, agent if isinstance(agent, str) else None, provider if isinstance(provider, str) else None)
            _bucket_slot(scan.cache, key)[1] += int(blocks)

    rows = []
    for project, agent, provider in sorted(scan.cache, key=lambda k: (k[0], k[1] or '', k[2] or '')):
        logical, allocated, count = scan.cache[project, agent, provider]
        rows.append({
            'project': project,
            'agent': agent.removeprefix(project + ':') if agent else None,
            'provider': provider,
            'logical_bytes': logical,
            'allocated_bytes': allocated if has_allocated else None,
            'file_count': count,
        })
    return rows


def _view(records: dict[str, list[int]], has_allocated: bool) -> dict[str, dict[str, object]]:
    result: dict[str, dict[str, object]] = {}
    for key, totals in sorted(records.items()):
        if not has_allocated and totals[0] == 0 and totals[2] == 0:
            continue
        result[key] = {
            'logical_bytes': totals[0],
            'allocated_bytes': totals[1] if has_allocated else None,
            'file_count': totals[2],
        }
    return result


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
