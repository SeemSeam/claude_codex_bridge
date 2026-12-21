from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
import sys
from typing import TYPE_CHECKING

from .discovery import ResourceProject
from .process_roots import MobileRegistry, Root, collect_roots
from .process_source import Memory, ProcessInfo, ProcessSource

if TYPE_CHECKING:
    from .scope import ProjectScope


_MAX_PROCESSES = 4096
_METRICS = {
    'linux': ('pss_bytes', 'swap_pss_bytes', 'rss_bytes'),
    'macos': ('footprint_bytes', 'rss_bytes'),
}
_SAFE_ERROR_CODE_RE = re.compile(r'^[a-z][a-z0-9_]{0,63}$')
_PROJECT_KEY_RE = re.compile(r'^project_[1-9][0-9]*$')
_PROVIDER_BINARIES = {'deepseek': 'deepcode', 'qoder': 'qodercli', 'cursor': 'agent'}

__all__ = ['scan_memory', 'scan_memory_many']


def _native_source() -> ProcessSource | None:
    if sys.platform == 'linux':
        from .linux import LinuxSource
        return LinuxSource()
    if sys.platform == 'darwin':
        from .macos import MacOSSource
        return MacOSSource()
    return None


@dataclass(frozen=True)
class _Owner:
    role: str
    agent: str | None = None
    provider: str | None = None
    project: str | None = None
    dispatch: tuple[str, float | None] | None = field(default=None, compare=False)


def _matches(record: Root, info: ProcessInfo) -> bool:
    # A record written before this process existed points to a reused PID.
    # Never attach a tree by executable name alone, or follow arbitrary shells.
    if info.started_at > record.recorded_at:
        return False
    name = info.name.lower()
    python = name in ('python', 'python3') or name.startswith('python3.')
    if record.role in ('shared', 'core'):
        return python or name in ('ccb', 'ccbd', 'ccb-mobile-host', 'ccb-keeper')
    provider = record.provider
    if not provider:
        return False
    if name == provider or name.startswith(provider + '-') or name == _PROVIDER_BINARIES.get(provider):
        return True
    if record.role == 'helper':
        return python or name == 'ccb' or (provider == 'codex' and name in ('node', 'nodejs'))
    # Script-based providers can retain the name of the interpreter.
    return name in ('bun', 'node', 'nodejs', 'deno') or python


@dataclass
class _Problems:
    totals: dict[str, int]
    projects: dict[str, dict[str, int]] | None = None

    def record(self, reason: str, affected: Iterable[str | None]) -> None:
        # Count a failed observation once, even if multiple projects claimed it.
        self.totals[reason] += 1
        if self.projects is not None:
            for key in affected:
                if key in self.projects:
                    self.projects[key][reason] += 1


def _owner(
    records: list[tuple[str, Root]],
    info: ProcessInfo,
    problems: _Problems,
) -> _Owner | None:
    claims: set[_Owner] = set()
    claiming_projects: set[str] = set()
    for project_key, record in records:
        if _matches(record, info):
            owner_project = 'shared' if record.role == 'shared' else project_key
            claims.add(_Owner(record.role, record.agent, record.provider, owner_project, record.dispatch))
            if record.role != 'shared':
                claiming_projects.add(project_key)
        else:
            problems.record('stale_runtime', (project_key,) if record.role != 'shared' else ())
    if not claims:
        return None
    if len(claims) == 1:
        return claims.pop()
    # A provider PID can also have a helper PID file in its own runtime.
    if (
        len({(c.project, c.agent, c.provider) for c in claims}) == 1
        and {c.role for c in claims} == {'helper', 'provider'}
    ):
        return next(c for c in claims if c.role == 'provider')
    problems.record('conflicting_owners', claiming_projects)
    projects = {c.project for c in claims}
    if len(projects) == 1:
        only_project = next(iter(projects))
        if only_project not in (None, 'shared'):
            return _Owner('unattributed', project=only_project)
    return _Owner('unattributed')


def _child_owner(parent: _Owner, child: ProcessInfo) -> _Owner:
    if parent.role in ('shared', 'unattributed'):
        return parent
    role = 'tool'
    if parent.role in ('core', 'provider', 'helper'):
        name = child.name.lower()
        if name.startswith(('ccb-', 'ccbd', 'mcp-', 'npm exec')) or name == parent.provider:
            role = 'helper'
    return _Owner(role, parent.agent, parent.provider, parent.project)


def _error(exc: Exception) -> str:
    if isinstance(exc, PermissionError):
        return 'permission_denied'
    if isinstance(exc, (FileNotFoundError, ProcessLookupError)):
        return 'process_gone'
    return 'process_unavailable'


def _affected(
    owner: _Owner | None, records: Iterable[tuple[str, Root]],
) -> set[str | None]:
    if owner is not None and owner.project is not None:
        return {owner.project}
    return {key for key, record in records if record.role != 'shared'}


def _sample(
    source: ProcessSource,
    roots: list[tuple[str, Root]],
    errors: dict[str, int],
    project_errors: dict[str, dict[str, int]] | None = None,
):
    problems = _Problems(errors, project_errors)
    limited_projects: set[str | None] = set()
    # Queue all explicit claims before descendants. A nested Agent's own
    # runtime record takes precedence over inheritance from its launcher.
    claims: dict[int, list[tuple[str, Root]]] = defaultdict(list)
    for project_key, record in roots:
        claims[record.pid].append((project_key, record))
    queue: deque[tuple[int, ProcessInfo | None, _Owner | None]] = deque(
        (pid, None, None) for pid in claims
    )
    queued = set(claims)
    pending_roots = set(claims)
    inherited_fallbacks: dict[int, list[tuple[ProcessInfo, _Owner]]] = defaultdict(list)
    enqueued = len(queued)
    limited = enqueued > _MAX_PROCESSES
    remaining = _MAX_PROCESSES
    while queue and remaining:
        remaining -= 1
        pid, parent, inherited = queue.popleft()
        is_root = parent is None
        if is_root:
            pending_roots.discard(pid)
        owner = inherited
        try:
            info = source.info(pid)
            if is_root:
                owner = _owner(claims[pid], info, problems)
                if owner is None:
                    fallbacks = inherited_fallbacks.get(pid)
                    if not fallbacks:
                        # Not sampled: a verified live parent discovered later may still adopt it.
                        queued.discard(pid)
                        continue
                    matched_fallback: tuple[ProcessInfo, _Owner] | None = None
                    for cand_parent, cand_inherited in fallbacks:
                        if (
                            matched_fallback is None
                            and info.ppid == cand_parent.pid
                            and info.start >= cand_parent.start
                            and source.info(cand_parent.pid) == cand_parent
                        ):
                            matched_fallback = (cand_parent, cand_inherited)
                        else:
                            problems.record('process_changed', (cand_inherited.project,))
                    del inherited_fallbacks[pid]
                    if matched_fallback is None:
                        continue
                    parent, inherited = matched_fallback
                    owner = _child_owner(inherited, info)
                else:
                    inherited_fallbacks.pop(pid, None)
            else:
                if (
                    info.ppid != parent.pid
                    or info.start < parent.start
                    or source.info(parent.pid) != parent
                ):
                    problems.record('process_changed', (inherited.project,))
                    continue
                owner = _child_owner(inherited, info)
            try:
                memory = source.memory(pid)
            except (OSError, ValueError) as exc:
                # A missing procfs interface need not mean the process exited.
                # Its identity is checked again below.
                reason = 'process_unavailable' if isinstance(exc, FileNotFoundError) else _error(exc)
                problems.record(reason, _affected(owner, claims.get(pid, ())))
                memory = Memory()
            else:
                for key in _METRICS[source.platform]:
                    if getattr(memory, key) is None:
                        reason = key.removesuffix('_bytes') + '_unavailable'
                        problems.record(reason, _affected(owner, claims.get(pid, ())))
            try:
                children = source.children(pid)
            except (OSError, ValueError) as exc:
                reason = 'process_unavailable' if isinstance(exc, FileNotFoundError) else _error(exc)
                problems.record(reason, _affected(owner, claims.get(pid, ())))
                children = ()
            if source.info(pid) != info:
                problems.record('process_changed', _affected(owner, claims.get(pid, ())))
                continue
        except (OSError, ValueError) as exc:
            affected = _affected(owner, claims.get(pid, ()))
            affected.update(o.project for _, o in inherited_fallbacks.pop(pid, ()))
            problems.record(_error(exc), affected)
            continue
        yield owner, memory
        for child in dict.fromkeys(children):
            if child in queued:
                if child in pending_roots:
                    inherited_fallbacks[child].append((info, owner))
                continue
            if enqueued >= _MAX_PROCESSES:
                limited = True
                limited_projects.add(owner.project)
                break
            queued.add(child)
            enqueued += 1
            queue.append((child, info, owner))
    if limited:
        for pid, _, inherited in queue:
            limited_projects.update(_affected(inherited, claims.get(pid, ())))
            limited_projects.update(o.project for _, o in inherited_fallbacks.get(pid, ()))
        problems.record('process_limit', limited_projects)


def _bucket(metrics: tuple[str, ...]) -> dict[str, int | None]:
    return {
        'process_count': 0,
        **{key: 0 if key in metrics else None for key in Memory.__dataclass_fields__},
    }


def _add(bucket: dict[str, object], memory: Memory, metrics: tuple[str, ...]) -> None:
    bucket['process_count'] += 1
    for key in metrics:
        value = getattr(memory, key)
        # A missing component invalidates that metric, not the other ones.
        if value is None:
            bucket[key] = None
        elif bucket[key] is not None:
            bucket[key] += value


def _add_group(groups, label: str, memory: Memory, metrics: tuple[str, ...]) -> None:
    if label not in groups:
        groups[label] = _bucket(metrics)
    _add(groups[label], memory, metrics)

def _clear_metrics(bucket: dict[str, object]) -> None:
    bucket['process_count'] = None
    for key in Memory.__dataclass_fields__:
        bucket[key] = None


def _merge_errors(target: dict[str, int], raw: object) -> bool:
    if raw is None:
        return False
    if not isinstance(raw, Mapping):
        target['scope_invalid'] += 1
        return True
    added = False
    for reason, count in raw.items():
        if type(count) is not int or count <= 0:
            continue
        key = reason if isinstance(reason, str) and _SAFE_ERROR_CODE_RE.fullmatch(reason) else 'unknown_reason'
        target[key] += count
        added = True
    return added


def _resolve_platform(
    source: ProcessSource | None,
    *,
    need_source: bool,
    errors: dict[str, int],
) -> tuple[ProcessSource | None, str, tuple[str, ...], bool]:
    if source is None and need_source:
        try:
            source = _native_source()
        except (OSError, ValueError, AttributeError) as exc:
            errors[_error(exc)] += 1
    platform = source.platform if source is not None else {
        'linux': 'linux', 'darwin': 'macos',
    }.get(sys.platform, 'unsupported')
    metrics = _METRICS.get(platform, ())
    unsupported = not metrics or (source is None and need_source)
    return source, platform, metrics, unsupported


def scan_memory(project: ResourceProject, *, source: ProcessSource | None = None) -> dict[str, object]:
    """One bounded sample of verified project trees. No process table sweep."""
    observed_at = datetime.now(timezone.utc).isoformat()
    errors: dict[str, int] = defaultdict(int)
    _merge_errors(errors, project.errors_by_reason)
    source, platform, metrics, unsupported = _resolve_platform(
        source, need_source=project.trusted, errors=errors,
    )
    total = _bucket(metrics)
    groups = {key: {} for key in ('by_agent', 'by_provider', 'by_role')}
    if unsupported:
        errors['platform_unsupported'] += 1
    elif not project.trusted:
        errors['project_untrusted'] += 1
    else:
        roots = [('project_1', record) for record in collect_roots(project, errors)]
        for owner, memory in _sample(source, roots, errors):
            _add(total, memory, metrics)
            for key, label in (('by_agent', owner.agent), ('by_provider', owner.provider), ('by_role', owner.role)):
                if label is None:
                    continue
                _add_group(groups[key], label, memory, metrics)
    if errors and not total['process_count']:
        total = dict.fromkeys(total)
    return {
        'schema_version': 1,
        'report': 'resources',
        'observed_at': observed_at,
        'scope': 'project',
        'platform': platform,
        'coverage': 'unsupported' if unsupported else 'partial' if errors else 'complete',
        'errors_by_reason': dict(errors),
        **total,
        **groups,
    }


def _validate_scope_projects(
    scope: object,
    errors: dict[str, int],
) -> dict[str, ResourceProject]:
    _merge_errors(errors, getattr(scope, 'errors_by_reason', None))
    raw_projects = getattr(scope, 'projects', None)
    if not isinstance(raw_projects, Mapping):
        errors['scope_invalid'] += 1
        return {}
    candidates: dict[str, ResourceProject] = {}
    identities: dict[str, int] = defaultdict(int)
    for key, project in raw_projects.items():
        if not isinstance(key, str) or _PROJECT_KEY_RE.fullmatch(key) is None:
            errors['invalid_project_key'] += 1
            continue
        candidates[key] = project
        project_id = getattr(project, 'project_id', None)
        if isinstance(project_id, str) and project_id:
            identities[project_id] += 1
    valid: dict[str, ResourceProject] = {}
    for key, project in candidates.items():
        project_id = getattr(project, 'project_id', None)
        if isinstance(project_id, str) and project_id and identities[project_id] > 1:
            errors['identity_conflict'] += 1
            continue
        valid[key] = project
    return valid


def scan_memory_many(
    scope: ProjectScope,
    *,
    source: ProcessSource | None = None,
    include_dispatch: bool = False,
) -> dict[str, object]:
    """One bounded sample across explicitly scoped projects; each PID is sampled once."""
    observed = datetime.now(timezone.utc)
    observed_at = observed.isoformat()
    errors: dict[str, int] = defaultdict(int)
    valid_projects = _validate_scope_projects(scope, errors)
    project_errors: dict[str, dict[str, int]] = {}
    trusted_projects: dict[str, ResourceProject] = {}
    for key, project in valid_projects.items():
        local = project_errors[key] = defaultdict(int)
        _merge_errors(local, getattr(project, 'errors_by_reason', None))
        _merge_errors(errors, local)
        if getattr(project, 'trusted', False) is True:
            trusted_projects[key] = project

    if not valid_projects and not errors:
        errors['scope_invalid'] += 1
    source, platform, metrics, unsupported = _resolve_platform(
        source, need_source=bool(trusted_projects), errors=errors,
    )
    total = _bucket(metrics)
    by_project: dict[str, dict[str, object]] = {}
    by_provider: dict[str, dict[str, int | None]] = {}
    by_role: dict[str, dict[str, int | None]] = {}

    if unsupported:
        errors['platform_unsupported'] += 1
    else:
        project_buckets = by_project
        all_roots: list[tuple[str, Root]] = []
        registry = MobileRegistry()
        for key, project in valid_projects.items():
            project_buckets[key] = {
                **_bucket(metrics),
                'by_agent': {},
                'by_provider': {},
                'by_role': {},
            }
            if key not in trusted_projects:
                project_errors[key]['project_untrusted'] += 1
                errors['project_untrusted'] += 1
                continue
            root_errors: dict[str, int] = {}
            project_roots = collect_roots(project, root_errors, registry=registry)
            _merge_errors(errors, root_errors)
            _merge_errors(project_errors[key], root_errors)
            for record in project_roots:
                all_roots.append((key, record))

        shared_bucket = _bucket(metrics)
        if trusted_projects and source is not None:
            for owner, memory in _sample(source, all_roots, errors, project_errors):
                _add(total, memory, metrics)
                if owner.provider is not None:
                    _add_group(by_provider, owner.provider, memory, metrics)
                _add_group(by_role, owner.role, memory, metrics)
                if owner.project == 'shared':
                    _add(shared_bucket, memory, metrics)
                elif owner.project in project_buckets:
                    bucket = project_buckets[owner.project]
                    _add(bucket, memory, metrics)
                    if owner.agent is not None:
                        _add_group(bucket['by_agent'], owner.agent, memory, metrics)
                        # Only attach runtime state after the provider PID itself
                        # passed both identity checks. A helper alone is not enough.
                        if include_dispatch and owner.role == 'provider' and owner.dispatch:
                            state, since = owner.dispatch
                            agent = bucket['by_agent'][owner.agent]
                            agent['dispatch'] = state
                            agent['provider'] = owner.provider
                            if since is not None and since <= observed.timestamp():
                                agent['idle_seconds'] = int(observed.timestamp() - since)
                    if owner.provider is not None:
                        _add_group(bucket['by_provider'], owner.provider, memory, metrics)
                    _add_group(bucket['by_role'], owner.role, memory, metrics)

        for key, bucket in project_buckets.items():
            local = project_errors[key]
            bucket['errors_by_reason'] = dict(local)
            bucket['coverage'] = 'partial' if local else 'complete'
            if local and not bucket['process_count']:
                _clear_metrics(bucket)
        if shared_bucket['process_count']:
            by_project['shared'] = shared_bucket

    if errors and not total['process_count']:
        total = dict.fromkeys(total)
    return {
        'schema_version': 2,
        'report': 'resources',
        'observed_at': observed_at,
        'scope': 'projects',
        'platform': platform,
        'coverage': 'unsupported' if unsupported else 'partial' if errors else 'complete',
        'errors_by_reason': dict(errors),
        **total,
        'by_project': by_project,
        'by_provider': by_provider,
        'by_role': by_role,
    }
