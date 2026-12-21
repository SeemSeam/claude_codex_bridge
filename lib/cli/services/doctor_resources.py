from __future__ import annotations

from pathlib import Path


def doctor_resources(
    *,
    cwd: Path | None = None,
    project: str | None = None,
) -> dict[str, object]:
    from resource_usage.discovery import resolve_project
    from resource_usage.memory import scan_memory

    current = Path(cwd) if cwd is not None else Path.cwd()
    resolved = resolve_project(current, project=project)
    return scan_memory(resolved)


def sanitize_doctor_resources_error(exc: BaseException) -> str:
    if isinstance(exc, PermissionError):
        return 'permission denied'
    if isinstance(exc, FileNotFoundError):
        return 'project path not found'
    if isinstance(exc, OSError):
        return 'resource scan I/O error'
    if isinstance(exc, ValueError):
        return 'invalid or unavailable project'
    return 'resource memory scan failed'


__all__ = [
    'doctor_resources',
    'sanitize_doctor_resources_error',
]
