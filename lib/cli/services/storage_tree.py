"""Panel-local storage tree. Only a reviewed, single-use server plan can delete files."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
import secrets
import time
from typing import Callable

from resource_usage.cleanup_selection import execute_agent_cache, review_agent_caches
from resource_usage.discovery import ResourceProject, resolve_project
from resource_usage.cleanup_guards import cleanup_blockers
from resource_usage.disk import scan_allocated_many
from resource_usage.scope import ProjectScope

from . import storage_reminders
from .agent_history_cleanup import HistoryManager, PREVIEW_TTL_SECONDS
from .agent_history_guards import dir_identity, effective_runtime_root
from .history_projects import HistoryProjectCatalog
from .history_retention import HistoryPolicy


_MAX_ITEMS = 20_000
_POLICY_KEYS = ('mode', 'retention_days', 'keep_last')
_SESSION_FIELDS = ('provider', 'modified_at', 'size_bytes', 'status', 'latest', 'current', 'pinned')
_READ_ERRORS = (ValueError, RuntimeError, OSError)
_ACTIVE = frozenset({
    'daemon_running', 'agent_active', 'pending_jobs_exist', 'stop_intent_missing', 'daemon_socket_present',
    'active_executions_exist', 'pending_delivery', 'pending_queue_items', 'hibernation_reference_active',
})


def _require(payload: dict, *keys: str) -> None:
    if payload.keys() != set(keys):
        raise ValueError('invalid_selection')


def _policy(payload: dict) -> HistoryPolicy:
    _require(payload, *_POLICY_KEYS)
    mode = payload['mode']
    if mode == 'manual':
        if payload['keep_last'] != 1:
            raise ValueError('invalid_keep_last')
        mode = 'count'
    return HistoryPolicy(mode, payload['retention_days'], payload['keep_last'], 'all')


def _issue(error: BaseException) -> str:
    code = str(error).partition(':')[0]
    if code in _ACTIVE:
        return 'active'
    if code in {'preview_expired', 'preview_not_found'}:
        return 'expired'
    if code in {'stale', 'project_binding_mismatch', 'candidate_modified_or_missing', 'preview_preflight_changed'}:
        return 'stale'
    if code == 'history_clear_limit':
        return 'limit'
    if code == 'partial':
        return 'partial'
    if code in {'error', 'delete_failed'} or isinstance(error, OSError):
        return 'failed'
    return 'unverified'


@dataclass(frozen=True)
class _Item:
    project: str
    agent: str | None
    kind: str
    key: str
    fingerprint: str
    size: int
    eligible: bool
    latest: bool = False


@dataclass(frozen=True)
class _Batch:
    project: str
    items: list[_Item]
    history: HistoryManager | None = None
    preview: str = ''
    candidates: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Review:
    token: str
    expires: float
    batches: list[_Batch]
    clearing: bool


class StorageTree:
    """Serialized by the panel's history, cache, disk and mutation locks."""

    def __init__(self, catalog: HistoryProjectCatalog, *, authorize: Callable[[], HistoryProjectCatalog] | None = None):
        self.catalog = catalog
        self.authorize = authorize
        self._secret = secrets.token_bytes(32)
        self._targets: dict[str, tuple] = {}
        self._invalidate()

    def _invalidate(self) -> None:
        self._scan_id = None
        self._review: _Review | None = None
        self._items: dict[str, _Item] = {}
        self._bindings: dict[str, tuple] = {}

    def handle(self, action: str, payload: dict) -> dict:
        if action == 'overview':
            _require(payload)
            return self._scan({}, overview=True)
        if action == 'plan':
            return self._plan(payload)
        if action == 'scan':
            return self._scan(payload)
        if action == 'review':
            return self._prepare(payload)
        if action == 'execute':
            return self._execute(payload)
        if action == 'cancel':
            _require(payload, 'token')
            self._consume(payload['token'])
        elif action == 'pin':
            _require(payload, 'scan_id', 'id', 'pinned')
            self._check_scan(payload)
            key = payload['id']
            item = self._items.get(key) if isinstance(key, str) else None
            if item is None or item.kind != 'history' or type(payload['pinned']) is not bool:
                raise ValueError('invalid_selection')
            project = self._resolve(item.project)
            self._invalidate()
            HistoryManager(project.project_root).set_tree_pin(item.agent, item.key, payload['pinned'])
            storage_reminders.invalidate_candidates()
        elif action == 'authorize':
            _require(payload)
            if self.authorize is None:
                raise RuntimeError('project_binding_mismatch')
            self.catalog.resolve('current')
            self.catalog = self.authorize()
            self.authorize = None
            self._targets.clear()
            self._invalidate()
        elif action == 'settings':
            storage_reminders.save_settings(payload)
            self._targets.clear()
            self._invalidate()
        elif action == 'snooze':
            _require(payload)
            storage_reminders.snooze()
        else:
            raise ValueError('invalid_selection')
        return {'ok': True}

    def _resolve(self, key: str, *, initial: bool = False) -> ResourceProject:
        entry = self.catalog.resolve(key)
        project = resolve_project(entry.project_root, str(entry.project_root))
        runtime = dir_identity(effective_runtime_root(project))
        if (entry.project_root != project.project_root or runtime is None
                or (entry.project_id and (entry.project_id != project.project_id or runtime != entry.runtime_id))):
            raise RuntimeError('project_binding_mismatch')
        binding = (project.project_id, runtime, project.roots)
        if initial:
            self._bindings[key] = binding
        elif not project.trusted or binding != self._bindings[key]:
            raise RuntimeError('project_binding_mismatch')
        elif blockers := cleanup_blockers(project):
            raise RuntimeError('agent_active' if _ACTIVE.intersection(blockers) else 'project_untrusted')
        return project

    def _add(self, item: _Item, row: dict) -> dict:
        # Keys survive a policy change but are neither reusable outside this panel
        # nor paths, session IDs, provider launch IDs or deletion capabilities.
        project_id, runtime, _ = self._bindings[item.project]
        identity = json.dumps((item.project, project_id, runtime, item.agent, item.kind, item.key)).encode('ascii')
        opaque = hashlib.blake2b(identity, key=self._secret, digest_size=16).hexdigest()
        if opaque in self._items:
            raise RuntimeError('project_binding_mismatch')
        self._items[opaque] = item
        return {'id': opaque, 'kind': item.kind, **row}

    def _plan(self, payload: dict) -> dict:
        """Resolve only handles issued for selectable Agents in the latest inventory."""
        _require(payload, 'targets', 'policy')
        targets = payload['targets']
        if (not isinstance(targets, list) or not 0 < len(targets) <= _MAX_ITEMS
                or not all(isinstance(i, str) for i in targets) or len(set(targets)) != len(targets)
                or not isinstance(payload['policy'], dict)):
            raise ValueError('invalid_selection')
        self._invalidate()
        selected = defaultdict(dict)
        for target in targets:
            if target not in self._targets:
                raise RuntimeError('stale')
            key, name, size, binding = self._targets[target]
            self._bindings[key] = binding
            selected[key][name] = size
        settings = storage_reminders.load_settings()
        policy = payload['policy'] or {k: settings[k] for k in _POLICY_KEYS}
        self._policy = _policy(policy)
        self._manual = policy['mode'] == 'manual'
        projects = []
        roots = []
        partial = False
        for entry in self.catalog.entries():
            key = entry['key']
            if key not in selected:
                continue
            project = self._resolve(key)
            roots.extend(path for _, path in project.roots)
            rows, issue = self._project_rows(key, project, selected[key], None, scoped=True)
            projects.append({**entry, 'issue': issue, 'agents': rows})
            if issue or any(a['issue'] for a in rows):
                partial = True
        if len(projects) != len(selected):
            raise RuntimeError('stale')
        reminder = None
        if all(policy[k] == settings[k] for k in _POLICY_KEYS):
            total = sum(item.size for item in self._items.values() if item.eligible)
            reminder = storage_reminders.panel_reminder(roots, total)
        self._scan_id = secrets.token_urlsafe(24)
        return {
            'scan_id': self._scan_id, 'policy': policy, 'partial': partial, 'projects': projects,
            'reminder': reminder, 'auto_check': settings['auto_check'], 'threshold_gb': settings['threshold_gb'],
        }

    def _scan(self, payload: dict, *, overview: bool = False) -> dict:
        self._invalidate()
        self._targets.clear()
        settings = storage_reminders.load_settings()
        policy = payload or {k: settings[k] for k in _POLICY_KEYS}
        self._policy = _policy(policy)
        self._manual = policy['mode'] == 'manual'
        entries = self.catalog.entries()
        resolved = {}
        for entry in entries:
            key = entry['key']
            try:
                resolved[key] = self._resolve(key, initial=True)
            except _READ_ERRORS:
                continue
        missing = len(entries) - len(resolved)
        disk = scan_allocated_many(ProjectScope(resolved, {'invalid_project_scope': missing} if missing else {}))
        agents = defaultdict(dict)
        for name, bucket in disk['by_agent'].items():
            project, _, agent = name.partition(':')
            if agent:
                agents[project][agent] = bucket['allocated_bytes']
        projects = []
        partial = disk['coverage'] != 'complete' or bool(self.catalog.excluded_count)
        for entry in entries:
            key = entry['key']
            size = disk['by_project'].get(key, {}).get('allocated_bytes')
            project = resolved.get(key)
            rows, issue = self._project_rows(key, project, agents[key], size, overview=overview)
            if overview and not issue:
                for row in rows:
                    if row['name']:
                        handle = secrets.token_urlsafe(20)
                        self._targets[handle] = key, row['name'], row['allocated_bytes'], self._bindings[key]
                        row['target'] = handle
            rows.sort(key=lambda a: a['allocated_bytes'] or 0, reverse=True)
            projects.append({**entry, 'allocated_bytes': size, 'issue': issue, 'agents': rows})
            if (issue and not (overview and issue == 'active')) or any(a['issue'] for a in rows):
                partial = True
        projects.sort(key=lambda p: p['allocated_bytes'] or 0, reverse=True)
        reminder = None
        if all(policy[k] == settings[k] for k in _POLICY_KEYS):
            roots = [path for project in resolved.values() if project.trusted for _, path in project.roots]
            total = None if overview else sum(item.size for item in self._items.values() if item.eligible)
            reminder = storage_reminders.panel_reminder(roots, total)
        scan_id = secrets.token_urlsafe(24)
        if not overview:
            self._scan_id = scan_id
        return {
            'scan_id': scan_id, 'policy': policy, 'allocated_bytes': disk['allocated_bytes'],
            'partial': partial, 'excluded_count': self.catalog.excluded_count, 'projects': projects,
            'reminder': reminder, 'auto_check': settings['auto_check'], 'threshold_gb': settings['threshold_gb'],
            'can_authorize': self.authorize is not None,
        }

    def _project_rows(self, key: str, project: ResourceProject | None, sizes: dict, total: int | None,
                      *, overview: bool = False, scoped: bool = False):
        agents = {}

        def agent_row(name):
            if name not in agents:
                agents[name] = {'name': name, 'allocated_bytes': sizes.get(name), 'issue': None, 'items': []}
            return agents[name]

        if total is not None:
            other = total - sum(size or 0 for size in sizes.values())
            if other > 0:
                sizes[None] = other
        for name in sizes:
            agent_row(name)
        if not project or not project.trusted:
            return list(agents.values()), 'unverified'
        blockers = cleanup_blockers(project)
        if blockers:
            return list(agents.values()), 'active' if _ACTIVE.intersection(blockers) else 'unverified'
        if overview:
            return list(agents.values()), None
        issue = None
        manager = HistoryManager(project.project_root)
        try:
            if scoped:
                # No project-wide history prescreen: preview verifies each requested Agent.
                candidates = ((name, None) for name in sizes)
            else:
                report = manager.scan()
                if report['coverage'] != 'complete':
                    issue = 'partial'
                candidates = ((a['agent'], a['history_count']) for a in report['agents'])
            for name, count in candidates:
                row = agent_row(name)
                if count == 0:
                    continue
                if (count or 0) + len(self._items) > _MAX_ITEMS:
                    row['issue'] = 'limit'
                    continue
                try:
                    preview = manager.tree_preview(name, self._policy)
                except _READ_ERRORS as exc:
                    row['issue'] = _issue(exc)
                    continue
                if len(preview['sessions']) + len(self._items) > _MAX_ITEMS:
                    row['issue'] = 'limit'
                    continue
                if preview['has_more']:
                    row['issue'] = 'limit'
                for session in preview['sessions']:
                    if session['status'] == 'unverified':
                        row['issue'] = 'unverified'
                    item = _Item(key, name, 'history', session['key'], session['fingerprint'],
                                 session['size_bytes'], bool(session['candidate_id']), session['latest'])
                    data = {k: session[k] for k in _SESSION_FIELDS}
                    row['items'].append(self._add(item, {'category': 'history', **data}))
        except _READ_ERRORS as exc:
            if str(exc) == 'project_binding_mismatch':
                raise
            issue = _issue(exc)
        if not self._manual and self._policy.mode != 'clear_all':
            try:
                groups = review_agent_caches(project, agents=set(sizes) if scoped else None)
            except _READ_ERRORS:
                issue = issue or 'cache_blocked'
            else:
                for group in groups:
                    if len(self._items) >= _MAX_ITEMS:
                        issue = 'limit'
                        break
                    category = group['category']
                    kind = 'log' if category == 'pane_crash_log' else 'cache'
                    item = _Item(key, group['agent'], kind, category, group['digest'], group['logical_bytes'], True)
                    agent_row(item.agent)['items'].append(self._add(item, {
                        'category': category, 'provider': None if kind == 'log' else category.partition('_')[0],
                        'status': 'eligible', 'size_bytes': item.size, 'modified_at': None,
                        'current': False, 'latest': False, 'pinned': False,
                    }))
        return list(agents.values()), issue

    def _check_scan(self, payload: dict) -> None:
        if not self._scan_id or self._scan_id != payload['scan_id']:
            raise RuntimeError('stale')

    def _prepare(self, payload: dict) -> dict:
        _require(payload, 'scan_id', 'ids')
        self._check_scan(payload)
        self._review = None
        ids = payload['ids']
        if (not isinstance(ids, list) or not 0 < len(ids) <= _MAX_ITEMS
                or not all(isinstance(i, str) and i in self._items and self._items[i].eligible for i in ids)
                or len(ids) != len(set(ids))):
            raise ValueError('invalid_selection')
        chosen = [self._items[i] for i in ids]
        by_project = defaultdict(list)
        for item in chosen:
            by_project[item.project].append(item)
        # Re-review on demand: the user can browse longer than a preview TTL.
        # Never admit a new candidate, or even a new version of a selected file.
        expires = time.monotonic() + PREVIEW_TTL_SECONDS
        batches = []
        clearing = self._policy.mode == 'clear_all'
        if clearing:
            scanned = Counter((i.project, i.agent) for i in self._items.values() if i.eligible)
            selected_counts = Counter((i.project, i.agent) for i in chosen)
            if any(count != scanned[group] for group, count in selected_counts.items()):
                raise ValueError('history_incomplete_selection')
        for key, items in by_project.items():
            project = self._resolve(key)
            histories = defaultdict(list)
            caches = None
            for item in items:
                if item.kind == 'history':
                    histories[item.agent].append(item)
                    continue
                if caches is None:
                    agents = {i.agent for i in items if i.kind != 'history'}
                    caches = {(g['agent'], g['category']): g['digest'] for g in review_agent_caches(project, agents=agents)}
                if caches.get((item.agent, item.key)) != item.fingerprint:
                    raise RuntimeError('stale')
                batches.append(_Batch(key, [item]))
            for agent, selected in histories.items():
                manager = HistoryManager(project.project_root)
                preview = manager.tree_preview(agent, self._policy)
                eligible = {s['key']: s for s in preview['sessions'] if s['candidate_id']}
                if clearing and (preview['has_more'] or len(selected) != len(eligible)):
                    raise ValueError('history_incomplete_selection')
                candidates = []
                for item in selected:
                    current = eligible.get(item.key)
                    if (not current or current['fingerprint'] != item.fingerprint
                            or current['latest'] != item.latest or current['size_bytes'] != item.size):
                        raise RuntimeError('stale')
                    candidates.append(current['candidate_id'])
                batches.append(_Batch(key, selected, manager, preview['preview_id'], tuple(candidates)))
        if time.monotonic() >= expires:
            raise RuntimeError('preview_expired')
        token = secrets.token_urlsafe(32)
        self._review = _Review(token, expires, batches, clearing)
        counts = Counter(i.kind for i in chosen)
        return {
            'token': token, 'count': len(chosen), 'logical_bytes': sum(i.size for i in chosen),
            'agents': len({(i.project, i.agent) for i in chosen if i.agent}), 'projects': len(by_project),
            'latest_count': sum(i.latest for i in chosen), 'history_count': counts['history'],
            'cache_count': counts['cache'], 'log_count': counts['log'],
        }

    def _consume(self, token: object) -> _Review:
        plan = self._review
        if not plan or not isinstance(token, str) or not secrets.compare_digest(plan.token.encode(), token.encode()):
            raise RuntimeError('preview_not_found')
        self._review = None
        return plan

    def _execute(self, payload: dict) -> dict:
        _require(payload, 'token', 'confirm', 'confirm_clear_all')
        plan = self._consume(payload['token'])
        if payload['confirm'] is not True or payload['confirm_clear_all'] is not plan.clearing:
            raise ValueError('history_confirmation_mismatch')
        if time.monotonic() >= plan.expires:
            raise RuntimeError('preview_expired')
        self._scan_id = None
        self._targets.clear()
        deleted = size = skipped = failed = 0
        issues = set()
        for batch in plan.batches:
            try:
                project = self._resolve(batch.project)
                if time.monotonic() >= plan.expires:
                    raise RuntimeError('preview_expired')
                if batch.history is not None:
                    result = batch.history.cleanup(batch.preview, list(batch.candidates), confirm_clear_all=plan.clearing)
                    deleted += result['deleted_count']
                    size += result['deleted_bytes']
                    skipped += result['skipped_count']
                    failed += result['failed_count']
                    if result.get('stopped_reason'):
                        issues.add(_issue(RuntimeError(result['stopped_reason'])))
                else:
                    item = batch.items[0]
                    execute_agent_cache(project, item.agent, item.key, item.fingerprint)
                    deleted += 1
                    size += item.size
            except _READ_ERRORS as exc:
                reason = _issue(exc)
                issues.add(reason)
                if reason in {'partial', 'failed'}:
                    failed += len(batch.items)
                else:
                    skipped += len(batch.items)
        self._invalidate()
        storage_reminders.invalidate_candidates()
        return {'deleted_count': deleted, 'deleted_bytes': size, 'skipped_count': skipped,
                'failed_count': failed, 'partial': bool(issues), 'issues': sorted(issues)}
