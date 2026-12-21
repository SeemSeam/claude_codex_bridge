"""Panel-only, one-shot process accounting. Never grant disk or runtime control."""
from __future__ import annotations

from collections.abc import Callable

from resource_usage.discovery import resolve_project
from resource_usage.memory import scan_memory_many
from resource_usage.scope import ProjectScope

from .history_projects import HistoryProjectCatalog, _runtime_identity


def sample_projects(
    catalog: HistoryProjectCatalog,
    authorize: Callable[[], HistoryProjectCatalog] | None,
    payload: dict[str, object],
) -> dict[str, object]:
    if set(payload) != {'scope'} or payload['scope'] not in ('current', 'configured', 'registered'):
        raise ValueError('invalid_project_scope')
    scope = payload['scope']
    catalog.resolve('current')
    if scope == 'registered':
        if authorize is None:
            raise RuntimeError('memory scan rejected')
        catalog = authorize()
    elif scope == 'configured' and len(catalog.keys) == 1:
        raise RuntimeError('memory scan rejected')

    projects = {}
    labels = {}
    excluded = 0 if scope == 'current' else catalog.excluded_count
    for entry in catalog.entries():
        if scope == 'current' and entry['key'] != 'current':
            continue
        try:
            bound = catalog.resolve(entry['key'])
            root = bound.project_root
            project = resolve_project(root, root)
            if bound.project_id is not None and (
                not project.trusted or project.project_id != bound.project_id
                or _runtime_identity(project) != bound.runtime_id
            ):
                raise RuntimeError('project_binding_mismatch')
        except (OSError, ValueError, RuntimeError):
            if entry['key'] == 'current':
                raise
            excluded += 1
            continue
        key = f'project_{len(projects) + 1}'
        labels[key] = entry['label']
        projects[key] = project

    report = scan_memory_many(ProjectScope(projects, {}), include_dispatch=True)
    for key, bucket in report['by_project'].items():
        if key in labels:
            bucket['label'] = labels[key]
    report['scope'] = 'project' if scope == 'current' else 'projects'
    report['excluded_count'] = excluded
    if excluded and report['coverage'] == 'complete':
        report['coverage'] = 'partial'
    return report
