"""Opt-in catalog of the projects whose agent history one Config UI session may manage.

A session is bound to exactly one project. Other projects join the catalog only
when the operator explicitly requests them at launch or in the disk panel and
the session token is ephemeral. Project-supplied tokens never grant other projects.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import os
from pathlib import Path
import re
import stat
from typing import Mapping

from project.discovery import CCB_DIRNAME
from resource_usage import process_roots
from resource_usage.discovery import ResourceProject, resolve_project
from resource_usage.scope import MAX_PROJECTS, resolve_registered_projects

HISTORY_PROJECTS_ENV = 'CCB_HISTORY_PROJECTS'
HISTORY_REGISTERED_VALUE = 'registered'
CURRENT_PROJECT_KEY = 'current'
EPHEMERAL_TOKEN_SOURCE = 'ephemeral'
_MAX_LABEL_CHARS = 120
_PROJECT_ID_RE = re.compile(r'^[0-9a-f]{64}$')


@dataclass(frozen=True)
class HistoryProject:
    key: str
    label: str
    project_root: Path
    root_id: tuple[int, int]
    anchor_id: tuple[int, int] | None
    project_id: str | None = None
    runtime_id: tuple[int, int] | None = None


class HistoryProjectCatalog:
    """Immutable after construction; the session's own project is always ``current`` and first."""

    def __init__(self, projects: tuple[HistoryProject, ...], *, excluded_count: int) -> None:
        self._projects = projects
        self._by_key = {project.key: project for project in projects}
        self._keys = frozenset(self._by_key)
        self._excluded_count = excluded_count

    @property
    def keys(self) -> frozenset[str]:
        return self._keys

    @property
    def excluded_count(self) -> int:
        return self._excluded_count

    def entries(self) -> list[dict[str, str]]:
        return [{'key': project.key, 'label': project.label} for project in self._projects]

    def resolve(self, key: str) -> HistoryProject:
        """Return the bound project, rejecting anything that changed since the catalog was bound.

        Opt-in projects also pin their project identity and effective runtime directory, so a
        re-initialized project or a relocated runtime is never managed through a stale binding.
        """
        project = self._by_key[key]
        root = project.project_root
        if _dir_identity(root) != project.root_id or _dir_identity(root / CCB_DIRNAME) != project.anchor_id:
            raise RuntimeError('project_binding_mismatch')
        if project.project_id is not None:
            resolved = _resolve(root)
            if (
                resolved is None
                or not resolved.trusted
                or resolved.project_id != project.project_id
                or _runtime_identity(resolved) != project.runtime_id
            ):
                raise RuntimeError('project_binding_mismatch')
        return project


def resolve_history_project_catalog(
    *,
    project_root: Path,
    bound_root: os.stat_result,
    environ: Mapping[str, str],
    token_injected: bool,
    token_source: str,
    include_user_registry: bool = False,
) -> HistoryProjectCatalog:
    """Build the catalog without writing anything; unusable opt-ins are counted, never fatal."""
    current = HistoryProject(
        key=CURRENT_PROJECT_KEY,
        label=_project_label(project_root.name, CURRENT_PROJECT_KEY),
        project_root=project_root,
        root_id=(int(bound_root.st_dev), int(bound_root.st_ino)),
        anchor_id=_dir_identity(project_root / CCB_DIRNAME),
    )
    requested: list[str] = []
    if not token_injected and token_source == EPHEMERAL_TOKEN_SOURCE:
        raw = str(environ.get(HISTORY_PROJECTS_ENV) or '')
        requested = [part.strip() for part in raw.split(os.pathsep) if part.strip()]
    if not requested:
        return HistoryProjectCatalog((current,), excluded_count=0)

    current_project = _resolve(project_root)
    current_project_id = current_project.project_id if current_project is not None else None
    current_runtime_id = _runtime_identity(current_project) if current_project is not None else None
    runtime_ids = {current_runtime_id} if current_runtime_id is not None else set()

    candidates: list[tuple[Path, str | None, str]] = []
    excluded = 0
    for item in requested:
        if item == HISTORY_REGISTERED_VALUE:
            continue
        if os.path.isabs(item) and len(candidates) < MAX_PROJECTS:
            candidates.append((Path(item), None, ''))
        else:
            excluded += 1
    if HISTORY_REGISTERED_VALUE in requested:
        registrations = _registered_projects(include_user_registry)
        explicit = {path for path, _, _ in candidates}
        for path, (claimed_id, label) in registrations.items():
            if path == project_root or path in explicit:
                continue
            if not claimed_id:
                excluded += 1
                continue
            candidates.append((path, claimed_id, label))

    scope = resolve_registered_projects(project_root, (path for path, _, _ in candidates))
    excluded += len(candidates) - len(scope.projects)
    projects = [current]
    for scope_key, project in scope.projects.items():
        requested_root, claimed_id, preferred_label = candidates[_scope_index(scope_key)]
        root_id = _dir_identity(project.project_root)
        anchor_id = _dir_identity(project.ccb_dir)
        runtime_id = _runtime_identity(project)
        if (
            root_id is None
            or anchor_id is None
            or runtime_id is None
            or anchor_id == current.anchor_id
            # A runtime shared with the session's project or an earlier opt-in is owned ambiguously.
            or runtime_id in runtime_ids
            or not project.trusted
            or not _PROJECT_ID_RE.fullmatch(project.project_id or '')
            or project.project_id == current_project_id
            or (claimed_id is not None and (project.project_id != claimed_id or project.project_root != requested_root))
        ):
            excluded += 1
            continue
        runtime_ids.add(runtime_id)
        key = f'p{len(projects)}'
        projects.append(
            HistoryProject(
                key=key,
                label=_project_label(preferred_label, _project_label(project.project_root.name, key)),
                project_root=project.project_root,
                root_id=root_id,
                anchor_id=anchor_id,
                project_id=project.project_id,
                runtime_id=runtime_id,
            )
        )
    return HistoryProjectCatalog(_distinguish_labels(tuple(projects)), excluded_count=excluded)


def _registered_projects(include_user_registry: bool) -> dict[Path, tuple[str, str]]:
    """Read registrations, not Mobile's online clients: stopped projects have no socket."""
    from mobile_gateway.project_registry import HOST_PROJECT_REGISTRY_FILENAME, HOST_PROJECT_REGISTRY_RECORD_TYPE

    directory, error = process_roots._resolve_mobile_host_state_dir()
    if error or directory is None or not process_roots._SUPPORTS_DIR_FD:
        return {}
    directories = [directory]
    if include_user_registry and not os.environ.get('CCB_MOBILE_HOST_STATE_HOME', '').strip():
        default = Path.home() / '.local/state/ccb/mobile'
        if default != directory:
            directories.append(default)
    projects = {}
    for directory in directories:
        fd, st, error = process_roots._open_dir_nofollow(directory)
        if fd is None:
            continue
        try:
            if st.st_uid != os.geteuid() or st.st_mode & 0o002:
                continue
            payload, _, error = process_roots._read_json_nofollow(
                fd, st.st_dev, HOST_PROJECT_REGISTRY_FILENAME, max_bytes=process_roots.MAX_MOBILE_REGISTRY_BYTES,
                require_user_owned=True,
            )
        except OSError:
            continue
        finally:
            os.close(fd)
        if (error or not payload or payload.get('record_type') != HOST_PROJECT_REGISTRY_RECORD_TYPE
                or not process_roots._valid_schema_version(payload.get('schema_version'), frozenset({1}))):
            continue
        entries = payload.get('projects')
        if not isinstance(entries, list) or len(entries) > process_roots.MAX_MOBILE_PROJECTS:
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            claimed_id = entry.get('project_id')
            root = process_roots._parse_abs_path(entry.get('project_root'), strict_str=True)
            if root is None or not isinstance(claimed_id, str) or not _PROJECT_ID_RE.fullmatch(claimed_id):
                continue
            # Old registrations outlive temporary workspaces. Never let them crowd out live anchors.
            if root in projects:
                if projects[root][0] != claimed_id:
                    projects[root] = ('', '')  # Ambiguous registration, regardless of registry order.
                continue
            anchor_fd, _, _ = process_roots._open_dir_nofollow(root / CCB_DIRNAME)
            if anchor_fd is None:
                continue
            os.close(anchor_fd)
            name = entry.get('display_name')
            projects[root] = (claimed_id, name if isinstance(name, str) else '')
    return projects


def _scope_index(scope_key: str) -> int:
    # Resolved scope keys use the 1-based position among the requested paths.
    return int(scope_key.rsplit('_', 1)[1]) - 1


def _distinguish_labels(projects: tuple[HistoryProject, ...]) -> tuple[HistoryProject, ...]:
    seen: set[str] = set()
    distinguished: list[HistoryProject] = []
    for project in projects:
        label = project.label
        if label in seen:
            ordinal = 2
            while f'{label} ({ordinal})' in seen:
                ordinal += 1
            project = replace(project, label=f'{label} ({ordinal})')
        seen.add(project.label)
        distinguished.append(project)
    return tuple(distinguished)


def _resolve(project_root: Path) -> ResourceProject | None:
    try:
        return resolve_project(project_root, str(project_root))
    except (OSError, ValueError):
        return None


def _runtime_identity(project: ResourceProject) -> tuple[int, int] | None:
    root = next((path for kind, path in project.roots if kind == 'runtime'), project.ccb_dir)
    return _dir_identity(Path(root))


def _project_label(name: object, fallback: str) -> str:
    label = ''.join(ch for ch in str(name or '') if ch.isprintable()).strip()
    if not label or '/' in label or '\\' in label or '..' in label or _PROJECT_ID_RE.fullmatch(label):
        return fallback
    return label[:_MAX_LABEL_CHARS]


def _dir_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISDIR(st.st_mode):
        return None
    return (int(st.st_dev), int(st.st_ino))


__all__ = [
    'CURRENT_PROJECT_KEY',
    'HISTORY_PROJECTS_ENV',
    'HISTORY_REGISTERED_VALUE',
    'HistoryProject',
    'HistoryProjectCatalog',
    'resolve_history_project_catalog',
]
