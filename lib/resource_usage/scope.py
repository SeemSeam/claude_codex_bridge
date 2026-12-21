"""Resolve only explicitly requested projects; never search for project peers."""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
import stat

from .discovery import DISCOVERY_ERROR_CODES, ResourceProject, resolve_project

MAX_PROJECTS = 64


@dataclass(frozen=True)
class ProjectScope:
    projects: dict[str, ResourceProject]
    errors_by_reason: dict[str, int]


def resolve_projects(cwd: Path | str, paths: Iterable[Path | str]) -> ProjectScope:
    return _resolve_projects(cwd, paths, MAX_PROJECTS)


def resolve_registered_projects(cwd: Path | str, paths: Iterable[Path | str]) -> ProjectScope:
    """Deduplicate both bounded host registries and explicit opt-ins as one scope."""
    from .process_roots import MAX_MOBILE_PROJECTS

    return _resolve_projects(cwd, paths, 2 * MAX_MOBILE_PROJECTS + MAX_PROJECTS)


def _resolve_projects(cwd: Path | str, paths: Iterable[Path | str], limit: int) -> ProjectScope:
    if isinstance(paths, (str, Path)):
        raise ValueError('invalid_project_list')
    errors: Counter[str] = Counter()
    identities: Counter[str] = Counter()
    seen: set[tuple[int, int]] = set()
    projects: dict[str, ResourceProject] = {}
    for index, path in enumerate(paths, 1):
        if index > limit:
            raise ValueError('too_many_projects')
        if not isinstance(path, (str, Path)):
            errors['invalid_project_path'] += 1
            continue
        try:
            project = resolve_project(cwd, project=path)
            anchor = project.ccb_dir.lstat()
        except ValueError as exc:
            reason = str(exc)
            errors[reason if reason in DISCOVERY_ERROR_CODES else 'invalid_project_path'] += 1
            continue
        except OSError:
            errors['project_anchor_invalid'] += 1
            continue
        if not stat.S_ISDIR(anchor.st_mode) or not anchor.st_ino:
            errors['project_anchor_invalid'] += 1
            continue
        key = (anchor.st_dev, anchor.st_ino)
        if key in seen:
            continue
        seen.add(key)
        projects[f'project_{index}'] = project
        if project.project_id:
            identities[project.project_id] += 1

    # No first-wins ownership: even the first copy of a duplicated ID is ambiguous.
    for label, project in tuple(projects.items()):
        if project.project_id and identities[project.project_id] > 1:
            del projects[label]
            errors['identity_conflict'] += 1
    return ProjectScope(projects, dict(errors))
