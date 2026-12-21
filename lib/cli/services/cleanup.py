from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import shutil

from cli.services.daemon import inspect_daemon
from provider_backends.claude.launcher_runtime.legacy_binary_cache import detach_legacy_claude_binary_cache
from provider_execution.state_store import ExecutionStateStore
from resource_usage.cleanup_preview import (
    LEGACY_PROJECT_CACHE_PROVIDERS,
    CleanupPlan,
    plan_in_project_cleanup,
)
from storage.locks import file_lock
from .legacy_provider_cache import cleanup_orphaned_legacy_provider_caches


_PENDING_JOB_STATUSES = {'accepted', 'queued', 'running'}

@dataclass(frozen=True)
class CleanupAction:
    provider: str
    kind: str
    path: str
    bytes_removed: int
    reason: str


@dataclass(frozen=True)
class CleanupSkipped:
    provider: str
    path: str
    reason: str


@dataclass(frozen=True)
class CleanupSummary:
    project_root: str
    project_id: str
    status: str
    deleted_bytes: int
    deleted_count: int
    skipped_count: int
    actions: tuple[CleanupAction, ...] = ()
    skipped: tuple[CleanupSkipped, ...] = ()


def cleanup_project_storage(context, command) -> CleanupSummary:
    if bool(getattr(command, 'dry_run', False)):
        raise RuntimeError('ccb cleanup --dry-run is preview-only and cannot execute')
    if getattr(command, 'selected_categories', ()) or getattr(command, 'confirm_digest', None) is not None:
        raise RuntimeError('selected cleanup cannot execute as full cleanup')
    with file_lock(context.paths.ccbd_dir / 'startup.lock'):
        _require_stopped_backend(context)
        _require_no_pending_jobs(context)
        actions: list[CleanupAction] = []
        plan = _require_complete_plan(context.paths)
        skipped: list[CleanupSkipped] = []
        _detach_legacy_claude_cache_links(
            context.paths,
            cache_roots=(context.paths.provider_external_cache_dir('claude'),),
            actions=actions,
        )
        if actions:
            # Detached external links no longer block retired project caches.
            plan = _require_complete_plan(context.paths)
        _execute_in_project_plan(context.paths, plan, actions=actions, skipped=skipped)
        _cleanup_legacy_provider_cache_roots(
            context.paths,
            roots=(context.paths.external_provider_cache_root,),
            actions=actions,
            skipped=skipped,
        )
        if bool(getattr(command, 'legacy_provider_caches', False)):
            _cleanup_orphaned_legacy_provider_caches(context.paths, actions=actions, skipped=skipped)
        return _cleanup_summary(
            context,
            actions=actions,
            skipped=skipped,
        )


def cleanup_current_project_legacy_provider_caches(
    context,
    *,
    measure_bytes: bool = False,
) -> CleanupSummary:
    """Clean only the stopped current project's retired Provider cache."""

    with file_lock(context.paths.ccbd_dir / 'startup.lock'):
        _require_stopped_backend(context)
        _require_no_pending_jobs(context)
        actions: list[CleanupAction] = []
        skipped: list[CleanupSkipped] = []
        _detach_legacy_claude_cache_links(
            context.paths,
            cache_roots=(
                context.paths.provider_external_cache_dir('claude'),
                context.paths.shared_cache_dir / 'claude',
            ),
            actions=actions,
        )
        _cleanup_legacy_provider_cache_roots(
            context.paths,
            roots=(context.paths.external_provider_cache_root, context.paths.shared_cache_dir),
            actions=actions,
            skipped=skipped,
            measure_bytes=measure_bytes,
        )
        return _cleanup_summary(
            context,
            actions=actions,
            skipped=skipped,
        )


def current_project_legacy_provider_cache_present(layout) -> bool:
    for root in (layout.external_provider_cache_root, layout.shared_cache_dir):
        for provider in LEGACY_PROJECT_CACHE_PROVIDERS:
            candidate = root / provider
            if candidate.exists() or candidate.is_symlink():
                return True
    return False

def _cleanup_summary(
    context,
    *,
    actions: list[CleanupAction],
    skipped: list[CleanupSkipped],
) -> CleanupSummary:
    return CleanupSummary(
        project_root=str(context.project.project_root),
        project_id=context.project.project_id,
        status='ok',
        deleted_bytes=sum(item.bytes_removed for item in actions),
        deleted_count=len(actions),
        skipped_count=len(skipped),
        actions=tuple(actions),
        skipped=tuple(skipped),
    )


def _require_stopped_backend(context) -> None:
    _manager, _guard, inspection = inspect_daemon(context)
    phase = str(getattr(inspection, 'phase', '') or '').strip()
    desired_state = str(getattr(inspection, 'desired_state', '') or '').strip()
    if getattr(inspection, 'pid_alive', False) or getattr(inspection, 'socket_connectable', False):
        raise RuntimeError('ccb cleanup requires stopped ccbd; run `ccb kill` first')
    if phase not in {'', 'unmounted', 'failed'}:
        raise RuntimeError(f'ccb cleanup requires stopped ccbd; current phase={phase}')
    if desired_state and desired_state != 'stopped':
        raise RuntimeError(f'ccb cleanup requires stopped ccbd; desired_state={desired_state}')


def _require_no_pending_jobs(context) -> None:
    execution_summary = ExecutionStateStore(context.paths).summary()
    active_execution_count = int(execution_summary.get('active_execution_count') or 0)
    pending_items_count = int(execution_summary.get('pending_items_count') or 0)
    terminal_pending_count = int(execution_summary.get('terminal_pending_count') or 0)
    pending_job_count = _pending_job_count(context.paths)
    if active_execution_count or pending_items_count or terminal_pending_count or pending_job_count:
        raise RuntimeError(
            'ccb cleanup refused: pending ask jobs exist; wait for completion or run `ccb kill` after terminalization'
        )


def _pending_job_count(layout) -> int:
    roots = [layout.agents_dir, layout.ccbd_dir / 'targets']
    count = 0
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob('jobs.jsonl')):
            count += _pending_job_count_in_file(path)
    return count


def _pending_job_count_in_file(path: Path) -> int:
    latest_by_job: dict[str, str] = {}
    unreadable_or_malformed_count = 0
    try:
        handle = path.open('r', encoding='utf-8')
    except OSError:
        return 1
    with handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            try:
                record = json.loads(text)
            except json.JSONDecodeError:
                unreadable_or_malformed_count += 1
                continue
            if not isinstance(record, dict):
                unreadable_or_malformed_count += 1
                continue
            job_id = str(record.get('job_id') or '').strip()
            if not job_id:
                continue
            latest_by_job[job_id] = str(record.get('status') or '').strip().lower()
    return (
        sum(1 for status in latest_by_job.values() if status in _PENDING_JOB_STATUSES)
        + unreadable_or_malformed_count
    )


def _require_complete_plan(layout) -> CleanupPlan:
    plan = plan_in_project_cleanup(layout.runtime_state_root)
    if plan.blocked or plan.errors:
        raise RuntimeError('ccb cleanup refused: incomplete project cache inventory')
    return plan


def _execute_in_project_plan(
    layout,
    plan: CleanupPlan,
    *,
    actions: list[CleanupAction],
    skipped: list[CleanupSkipped],
) -> None:
    for item in plan.skipped:
        skipped.append(
            CleanupSkipped(
                provider=item.provider,
                path=str(item.path),
                reason=item.reason,
            )
        )
    shared_claude_root = layout.shared_cache_dir / 'claude'
    for candidate in plan.candidates:
        if candidate.kind == 'legacy_cache_link':
            if candidate.detach_home is None:
                continue
            result = detach_legacy_claude_binary_cache(
                candidate.detach_home,
                cache_roots=(shared_claude_root,),
            )
            if result.get('status') != 'ok':
                continue
            actions.append(
                CleanupAction(
                    provider=candidate.provider,
                    kind=candidate.kind,
                    path=str(result.get('versions_dir') or candidate.path),
                    bytes_removed=0,
                    reason=candidate.reason,
                )
            )
            continue
        if candidate.kind == 'legacy_project_cache' and candidate.provider == 'claude':
            if _managed_claude_cache_references(layout, candidate.path):
                skipped.append(
                    CleanupSkipped(
                        provider='claude',
                        path=str(candidate.path),
                        reason='legacy_cache_still_referenced',
                    )
                )
                continue
        _remove_tree(
            candidate.path,
            root=candidate.root,
            provider=candidate.provider,
            kind=candidate.kind,
            reason=candidate.reason,
            actions=actions,
            skipped=skipped,
        )
    _remove_empty_dirs(layout.shared_cache_dir, stop_at=layout.shared_cache_dir.parent)


def _detach_legacy_claude_cache_links(
    layout,
    *,
    cache_roots: tuple[Path, ...],
    actions: list[CleanupAction],
) -> None:
    agents_dir = layout.agents_dir
    if not agents_dir.exists():
        return
    for home in sorted(agents_dir.glob('*/provider-state/claude/home')):
        result = detach_legacy_claude_binary_cache(home, cache_roots=cache_roots)
        if result.get('status') != 'ok':
            continue
        actions.append(
            CleanupAction(
                provider='claude',
                kind='legacy_cache_link',
                path=str(result.get('versions_dir') or ''),
                bytes_removed=0,
                reason='legacy_claude_binary_cache_detached',
            )
        )


def _cleanup_legacy_provider_cache_roots(
    layout,
    *,
    roots: tuple[Path, ...],
    actions: list[CleanupAction],
    skipped: list[CleanupSkipped],
    measure_bytes: bool = True,
) -> None:
    for root in roots:
        for provider in LEGACY_PROJECT_CACHE_PROVIDERS:
            cache_dir = root / provider
            if not cache_dir.exists() and not cache_dir.is_symlink():
                continue
            if provider == 'claude' and _managed_claude_cache_references(layout, cache_dir):
                skipped.append(
                    CleanupSkipped(
                        provider='claude',
                        path=str(cache_dir),
                        reason='legacy_cache_still_referenced',
                    )
                )
                continue
            _remove_tree(
                cache_dir,
                root=root,
                provider=provider,
                kind='legacy_project_cache',
                reason='legacy_project_provider_cache',
                actions=actions,
                skipped=skipped,
                measure_bytes=measure_bytes,
            )
        _remove_empty_dirs(root, stop_at=root.parent)
    if layout.external_provider_cache_root in roots:
        _remove_empty_dirs(
            layout.external_provider_cache_root.parent,
            stop_at=layout.external_provider_cache_root.parent.parent,
        )

def _cleanup_orphaned_legacy_provider_caches(
    layout,
    *,
    actions: list[CleanupAction],
    skipped: list[CleanupSkipped],
) -> None:
    projects_root = layout.external_provider_cache_root.parent.parent
    sweep = cleanup_orphaned_legacy_provider_caches(
        projects_root,
        measure_bytes=True,
    )
    actions.extend(
        CleanupAction(
            provider=item.provider,
            kind='legacy_project_cache',
            path=item.path,
            bytes_removed=item.bytes_removed,
            reason=item.reason,
        )
        for item in sweep.removals
    )
    skipped.extend(
        CleanupSkipped(
            provider=item.provider,
            path=item.path,
            reason=item.reason,
        )
        for item in sweep.preserved
    )


def _managed_claude_cache_references(layout, cache_root: Path) -> bool:
    versions_root = cache_root / 'versions'
    agents_dir = layout.agents_dir
    if not agents_dir.exists():
        return False
    for home in sorted(agents_dir.glob('*/provider-state/claude/home')):
        versions_dir = home / '.local' / 'share' / 'claude' / 'versions'
        if not versions_dir.is_symlink():
            continue
        try:
            if versions_dir.resolve(strict=False) == versions_root.resolve(strict=False):
                return True
        except Exception:
            continue
    return False


def _remove_empty_dirs(path: Path, *, stop_at: Path) -> None:
    current = path
    stop = stop_at.resolve(strict=False)
    while current != stop:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _remove_tree(
    path: Path,
    *,
    root: Path,
    provider: str,
    kind: str,
    reason: str,
    actions: list[CleanupAction],
    skipped: list[CleanupSkipped],
    measure_bytes: bool = True,
) -> None:
    if path.is_symlink():
        skipped.append(CleanupSkipped(provider=provider, path=str(path), reason='symlink_not_removed'))
        return
    if not _is_within(path, root):
        skipped.append(CleanupSkipped(provider=provider, path=str(path), reason='path_out_of_bounds'))
        return
    size = _tree_size(path) if measure_bytes else 0
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    except FileNotFoundError:
        return
    except OSError:
        skipped.append(CleanupSkipped(provider=provider, path=str(path), reason='remove_failed'))
        return
    actions.append(
        CleanupAction(
            provider=provider,
            kind=kind,
            path=str(path),
            bytes_removed=size,
            reason=reason,
        )
    )


def _tree_size(path: Path) -> int:
    total = 0
    if not path.exists() and not path.is_symlink():
        return 0
    if path.is_file() or path.is_symlink():
        return _lstat_size(path)
    for child in path.rglob('*'):
        total += _lstat_size(child)
    return total


def _lstat_size(path: Path) -> int:
    try:
        return int(path.lstat().st_size)
    except OSError:
        return 0


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except Exception:
        return False


__all__ = [
    'CleanupAction',
    'CleanupSkipped',
    'CleanupSummary',
    'cleanup_current_project_legacy_provider_caches',
    'cleanup_project_storage',
    'current_project_legacy_provider_cache_present',
]
