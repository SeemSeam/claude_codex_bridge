from __future__ import annotations

from pathlib import Path

from storage_classification import summarize_storage, summarize_storage_compact


def doctor_storage_summary(context, *, compact: bool = False) -> dict[str, object]:
    if compact:
        return summarize_storage_compact(context)
    return summarize_storage(context)


def doctor_storage_allocated(
    *,
    cwd: Path | None = None,
    project: str | None = None,
) -> dict[str, object]:
    from resource_usage.discovery import resolve_project
    from resource_usage.disk import scan_allocated

    current = Path(cwd) if cwd is not None else Path.cwd()
    resolved = resolve_project(current, project=project)
    return scan_allocated(resolved)


def sanitize_doctor_storage_error(exc: BaseException) -> str:
    if isinstance(exc, PermissionError):
        return 'permission denied'
    if isinstance(exc, FileNotFoundError):
        return 'project path not found'
    if isinstance(exc, OSError):
        return 'storage scan I/O error'
    if isinstance(exc, ValueError):
        return 'invalid or unavailable project'
    return 'storage allocated scan failed'


__all__ = [
    'doctor_storage_allocated',
    'doctor_storage_summary',
    'sanitize_doctor_storage_error',
]
