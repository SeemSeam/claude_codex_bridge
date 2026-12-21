from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import secrets
import threading
import time
from typing import Callable

from resource_usage.discovery import ResourceProject, resolve_project
from storage.locks import file_lock

from .agent_history_guards import (
    ALLOWED_HISTORY_RETENTION_DAYS,
    DEFAULT_HISTORY_RETENTION_DAYS,
    HISTORY_WINDOW_DAYS,
    FileVersion,
    ProtectedReferences,
    TranscriptRecord,
    check_no_symlink_between,
    collect_protected_references,
    dir_identity,
    discover_known_agents,
    effective_runtime_root,
    inspect_agent_runtime,
    is_symlink_lstat,
    lexical_path,
    matches_protected_reference,
    normalize_agent_name_strict,
    project_untrusted_reason,
    require_stopped_and_idle_project,
    safe_unlink_verified,
    scan_managed_transcripts,
    validate_retention_days,
)
from .history_evidence import verify_provider
from .history_retention import HistoryPolicy, latest_paths
from .history_pins import (
    load_history_pins,
    session_key,
    store_history_pins,
    transcript_fingerprint,
    validate_session_key,
)

PREVIEW_TTL_SECONDS = 120.0
PREVIEW_MAX_ENTRIES = 16
PREVIEW_MAX_CANDIDATES = 200
AUDIT_MAX_ENTRIES = 100

_PIN_SCOPE_POLICY = HistoryPolicy('age', DEFAULT_HISTORY_RETENTION_DAYS, 1, 'all')


@dataclass(frozen=True)
class _ScopeRow:
    item: TranscriptRecord
    key: str
    activity_ns: int
    status: str
    latest: bool
    current: bool
    meta_sha256: str | None


@dataclass(frozen=True)
class _HistoryScope:
    protected: ProtectedReferences
    evidence_digest: str
    hashes: dict[Path, str]
    roots: dict[Path, Path]
    summary: dict[str, dict[str, object]]
    eligible: list[TranscriptRecord]
    total: int
    newest: set[Path]
    rows: tuple[_ScopeRow, ...]
    pins: dict[str, frozenset[str]]


@dataclass(frozen=True)
class _PreviewCandidate:
    candidate_id: str
    provider: str
    path: Path
    rel_path: str
    size_bytes: int
    mtime: float
    modified_at: str
    version: FileVersion
    meta_sha256: str


@dataclass(frozen=True)
class _PreviewRecord:
    preview_id: str
    created_at_epoch: float
    expires_at_epoch: float
    cutoff_epoch: float | None
    project_root: Path
    project_id: str
    project_root_id: tuple[int, int]
    ccb_dir_id: tuple[int, int]
    runtime_root_id: tuple[int, int]
    agent: str
    policy: HistoryPolicy
    protected_digest: str
    lineage_digest: str
    eligible_digest: str
    candidates: dict[str, _PreviewCandidate]


class HistoryManager:
    """Project-bound, read-safe history scanner and two-phase verified cleanup manager."""

    def __init__(
        self,
        project_root: Path,
        *,
        clock: Callable[[], datetime | float] | None = None,
        preview_ttl_s: float = PREVIEW_TTL_SECONDS,
        max_previews: int = PREVIEW_MAX_ENTRIES,
        max_candidates: int = PREVIEW_MAX_CANDIDATES,
        inspect_daemon_fn: Callable | None = None,
    ) -> None:
        self._project_root = Path(project_root)
        self._clock = clock or time.time
        self._preview_ttl_s = max(1.0, float(preview_ttl_s))
        self._max_previews = max(1, int(max_previews))
        self._max_candidates = max(1, int(max_candidates))
        self._inspect_daemon_fn = inspect_daemon_fn
        self._lock = threading.RLock()
        self._previews: dict[str, _PreviewRecord] = {}
        self._audit: deque[dict[str, object]] = deque(maxlen=AUDIT_MAX_ENTRIES)

    def scan(
        self, *, mode: str = 'age', retention_days: int = 7, keep_last: int = 1, provider: str = 'all',
    ) -> dict[str, object]:
        """Metadata-only prescreen; the preview additionally verifies activity and lineage."""
        policy = HistoryPolicy(mode, retention_days, keep_last, provider)
        project = self._resolve_bound_project()
        runtime_root = effective_runtime_root(project)
        now_epoch = _now_epoch(self._clock())

        errors: dict[str, int] = dict(project.errors_by_reason)
        protected = collect_protected_references(project, runtime_root)
        _merge_errors(errors, protected.errors_by_reason)

        transcripts, pair_blocks, scan_errors, incomplete = scan_managed_transcripts(runtime_root)
        _merge_errors(errors, scan_errors)

        known_agents = discover_known_agents(runtime_root, protected, errors)
        by_agent: dict[str, list[TranscriptRecord]] = defaultdict(list)
        available_providers: set[str] = set()
        for item in transcripts:
            known_agents.add(item.agent)
            available_providers.add(item.provider)
            if not policy.includes(item.provider):
                continue
            by_agent[item.agent].append(item)

        project_block = project_untrusted_reason(project)
        pins = load_history_pins(project.ccb_dir) if not project_block else {}

        agent_rows: list[dict[str, object]] = []
        for agent_name in sorted(known_agents):
            items = by_agent.get(agent_name, [])
            if policy.provider != 'all' and not items:
                continue
            providers = sorted({item.provider for item in items})
            runtime_info = inspect_agent_runtime(runtime_root, agent_name, check_pids=False)
            agent_hibernated = runtime_info.hibernated or agent_name in protected.hibernated_agents

            pair_block_reason = {
                provider: _scan_provider_block_reason(
                    agent=agent_name,
                    provider=provider,
                    project_block=project_block,
                    runtime_info=runtime_info,
                    agent_hibernated=agent_hibernated,
                    protected=protected,
                    pair_blocks=pair_blocks,
                )
                for provider in providers
            }
            agent_blocked_reason = _agent_window_blocked_reason(
                providers=providers,
                project_block=project_block,
                runtime_info=runtime_info,
                agent_hibernated=agent_hibernated,
                pair_block_reason=pair_block_reason,
            )

            newest = latest_paths(items, 1)
            agent_pins = pins.get(agent_name)
            pinned_paths = {
                item.path for item in items
                if session_key(project.project_id, agent_name, item.provider, item.rel_path) in agent_pins
            } if agent_pins else set()

            def summarize(cutoff: float | None, keep: set[Path]) -> dict[str, object]:
                protected_count = protected_bytes = 0
                recent_count = recent_bytes = 0
                candidate_count = candidate_bytes = 0

                for item in items:
                    is_protected = (
                        item.version.nlink != 1
                        or item.path in keep
                        or item.path in pinned_paths
                        or matches_protected_reference(item, protected)
                    )
                    if is_protected:
                        protected_count += 1
                        protected_bytes += item.size_bytes
                    elif cutoff is not None and item.mtime >= cutoff:
                        recent_count += 1
                        recent_bytes += item.size_bytes
                    elif pair_block_reason.get(item.provider) is not None:
                        protected_count += 1
                        protected_bytes += item.size_bytes
                    else:
                        candidate_count += 1
                        candidate_bytes += item.size_bytes

                return {
                    'protected_count': protected_count,
                    'protected_bytes': protected_bytes,
                    'recent_count': recent_count,
                    'recent_bytes': recent_bytes,
                    'candidate_count': candidate_count,
                    'candidate_bytes': candidate_bytes,
                    'blocked_reason': agent_blocked_reason,
                }

            windows = {str(days): summarize(now_epoch - days * 86400, newest) for days in HISTORY_WINDOW_DAYS}
            selection = windows.get(str(policy.retention_days)) if policy.keep_last == 1 else None
            if selection is None:
                selection = summarize(policy.cutoff(now_epoch), latest_paths(items, policy.keep_last))

            agent_rows.append(
                {
                    'agent': agent_name,
                    'providers': providers,
                    'provider_blocks': {key: reason for key, reason in pair_block_reason.items() if reason},
                    'status': runtime_info.status,
                    'history_bytes': sum(item.size_bytes for item in items),
                    'history_count': len(items),
                    'windows': windows,
                    'selection': selection,
                }
            )

        return {
            'coverage': 'partial' if (incomplete or bool(errors)) else 'complete',
            'generated_at': _iso_from_epoch(now_epoch),
            'errors_by_reason': dict(sorted(errors.items())),
            'available_providers': sorted(available_providers),
            'agents': agent_rows,
        }

    def preview(
        self, agent: str, retention_days: int, *, mode: str | None = None, keep_last: int = 1, provider: str = 'all',
    ) -> dict[str, object]:
        """Generate a short-lived, single-use, project-bound preview batch for one agent."""
        agent_name = normalize_agent_name_strict(agent)
        if mode is None:
            validate_retention_days(retention_days)
            mode = 'age'
        policy = HistoryPolicy(mode, retention_days, keep_last, provider)

        now_epoch = _now_epoch(self._clock())
        project, runtime_root, scope = self._review_scope(agent_name, policy, now_epoch)

        has_more = len(scope.eligible) > self._max_candidates
        batch = scope.eligible[: self._max_candidates]
        record, candidates_by_id = self._stage_preview(
            project=project,
            runtime_root=runtime_root,
            agent_name=agent_name,
            policy=policy,
            scope=scope,
            batch=batch,
            now_epoch=now_epoch,
        )
        public_candidates: list[dict[str, object]] = [
            {
                'id': cid,
                'provider': cand.provider,
                'modified_at': cand.modified_at,
                'size_bytes': cand.size_bytes,
                'latest': cand.path in scope.newest,
            }
            for cid, cand in candidates_by_id.items()
        ]
        return {
            'preview_id': record.preview_id,
            'expires_at': _iso_from_epoch(record.expires_at_epoch),
            'agent': agent_name,
            'retention_days': policy.retention_days,
            'mode': policy.mode,
            'keep_last': policy.keep_last,
            'provider': policy.provider,
            'provider_summary': scope.summary,
            'retained_count': scope.total - len(batch),
            'latest_included': any(item.path in scope.newest for item in batch),
            'candidates': public_candidates,
            'has_more': has_more,
        }

    def tree_preview(self, agent: str, policy: HistoryPolicy) -> dict[str, object]:
        """List every managed transcript of one agent, bound to a single-use preview like preview().

        ``candidate_id`` is null for every row cleanup() must skip: protected, retained, pinned,
        unverified and over-batch (``limit``) rows. ``key`` is stable across reviews and managers;
        ``fingerprint`` follows the file version and verified evidence hash.
        """
        agent_name = normalize_agent_name_strict(agent)
        now_epoch = _now_epoch(self._clock())
        project, runtime_root, scope = self._review_scope(agent_name, policy, now_epoch)

        has_more = len(scope.eligible) > self._max_candidates
        record, candidates = self._stage_preview(
            project=project,
            runtime_root=runtime_root,
            agent_name=agent_name,
            policy=policy,
            scope=scope,
            batch=scope.eligible[: self._max_candidates],
            now_epoch=now_epoch,
        )

        candidate_ids = {cand.path: cid for cid, cand in candidates.items()}
        sessions: list[dict[str, object]] = []
        for row in scope.rows:
            status = row.status
            candidate_id = candidate_ids.get(row.item.path) if status == 'eligible' else None
            if status == 'eligible' and candidate_id is None:
                status = 'limit'
            sessions.append(
                {
                    'key': row.key,
                    'fingerprint': transcript_fingerprint(row.item.version, row.meta_sha256),
                    'provider': row.item.provider,
                    'modified_at': _iso_from_epoch(row.activity_ns / 1e9),
                    'size_bytes': row.item.size_bytes,
                    'latest': row.latest,
                    'current': row.current,
                    'pinned': status == 'pinned',
                    'status': status,
                    'candidate_id': candidate_id,
                }
            )
        return {'preview_id': record.preview_id, 'has_more': has_more, 'sessions': sessions}

    def set_tree_pin(self, agent: str, key: str, pinned: bool) -> None:
        """Persist or clear one transcript pin under startup.lock; a pin only ever adds protection."""
        agent_name = normalize_agent_name_strict(agent)
        session_key = validate_session_key(key)
        if type(pinned) is not bool:
            raise ValueError('invalid_pin_flag: pinned must be a boolean')

        # Pre-lock checks so rejected requests do not create startup.lock
        project, runtime_root = self._require_trusted_project()
        binding = _capture_binding(project, runtime_root)
        layout = require_stopped_and_idle_project(
            project,
            runtime_root,
            agent_name,
            inspect_daemon_fn=self._inspect_daemon_fn,
        )

        ccbd_dir = layout.ccbd_dir
        lock_path = ccbd_dir / 'startup.lock'
        if is_symlink_lstat(ccbd_dir) or is_symlink_lstat(lock_path):
            raise RuntimeError('symlink_detected: project lock path is a symlink')

        with file_lock(lock_path):
            project, runtime_root = self._require_trusted_project()
            if _binding_changed(binding, project, runtime_root):
                raise RuntimeError('project_binding_mismatch: project root or identity changed before the pin was stored')
            require_stopped_and_idle_project(
                project,
                runtime_root,
                agent_name,
                inspect_daemon_fn=self._inspect_daemon_fn,
            )
            scope = self._evaluate_scope(
                project=project,
                runtime_root=runtime_root,
                agent_name=agent_name,
                cutoff_epoch=_PIN_SCOPE_POLICY.cutoff(_now_epoch(self._clock())),
                policy=_PIN_SCOPE_POLICY,
            )
            live_keys = {row.key for row in scope.rows}
            if session_key not in live_keys:
                raise ValueError('unknown_session_key: key does not identify a transcript of this agent')
            # A pin without a transcript protects nothing; drop those of the agent being written.
            agent_pins = scope.pins.get(agent_name, frozenset()) & live_keys
            agent_pins = (agent_pins | {session_key}) if pinned else (agent_pins - {session_key})
            pins = dict(scope.pins)
            if agent_pins:
                pins[agent_name] = agent_pins
            else:
                pins.pop(agent_name, None)
            store_history_pins(project.ccb_dir, pins)

    def cleanup(self, preview_id: str, ids: list[str], *, confirm_clear_all: bool = False) -> dict[str, object]:
        """Re-verify previewed candidates under startup.lock and delete only explicitly selected items."""
        cleaned_preview_id = _validate_preview_id(preview_id)
        selected_ids = _validate_candidate_ids(ids)

        now_epoch = _now_epoch(self._clock())
        with self._lock:
            record = self._previews.pop(cleaned_preview_id, None)
            self._evict_expired_locked(now_epoch)

        if record is None:
            raise RuntimeError('preview_not_found: preview token is unknown or already consumed')
        if now_epoch > record.expires_at_epoch:
            raise RuntimeError('preview_expired: preview token has expired')
        clearing = record.policy.mode == 'clear_all'
        if confirm_clear_all is not clearing:
            raise ValueError('history_confirmation_mismatch: confirmation must match the previewed mode')
        if clearing and len(selected_ids) != len(record.candidates):
            raise ValueError('history_incomplete_selection: clear all requires the entire verified batch')
        for cid in selected_ids:
            if cid not in record.candidates:
                raise RuntimeError('candidate_not_in_preview: requested candidate id is not in preview')

        # Pre-lock checks so rejected requests do not create startup.lock
        project, runtime_root = self._verify_project_binding(record)
        layout = require_stopped_and_idle_project(
            project,
            runtime_root,
            record.agent,
            inspect_daemon_fn=self._inspect_daemon_fn,
        )

        ccbd_dir = layout.ccbd_dir
        lock_path = ccbd_dir / 'startup.lock'
        if is_symlink_lstat(ccbd_dir) or is_symlink_lstat(lock_path):
            raise RuntimeError('symlink_detected: project lock path is a symlink')

        with file_lock(lock_path):
            if _now_epoch(self._clock()) > record.expires_at_epoch:
                raise RuntimeError('preview_expired: preview token expired before execution')

            locked_project, locked_runtime_root = self._verify_project_binding(record)
            require_stopped_and_idle_project(
                locked_project,
                locked_runtime_root,
                record.agent,
                inspect_daemon_fn=self._inspect_daemon_fn,
            )

            scope = self._evaluate_scope(
                project=locked_project,
                runtime_root=locked_runtime_root,
                agent_name=record.agent,
                cutoff_epoch=record.cutoff_epoch,
                policy=record.policy,
            )

            current_by_path = {item.path: item for item in scope.eligible}
            for cid in selected_ids:
                cand = record.candidates[cid]
                current_item = current_by_path.get(cand.path)
                if current_item is None:
                    raise RuntimeError('candidate_modified_or_missing: selected candidate is no longer eligible')
                if not check_no_symlink_between(scope.roots[cand.path], cand.path):
                    raise RuntimeError('symlink_detected: candidate path or parent became a symlink')
                if current_item.version.nlink != 1:
                    raise RuntimeError('hardlink_not_allowed: hard-linked transcripts cannot be deleted')
                if current_item.version != cand.version:
                    raise RuntimeError('candidate_modified_or_missing: selected candidate changed since preview')
                if scope.hashes.get(cand.path) != cand.meta_sha256:
                    raise RuntimeError('candidate_modified_or_missing: selected candidate changed since preview')

            if (
                scope.protected.snapshot_digest != record.protected_digest
                or scope.evidence_digest != record.lineage_digest
                or _eligible_digest(scope.eligible) != record.eligible_digest
            ):
                raise RuntimeError('preview_preflight_changed: history scope or bindings changed since preview')
            if _now_epoch(self._clock()) > record.expires_at_epoch:
                raise RuntimeError('preview_expired: preview expired during revalidation')
            if clearing:
                # Never let client ordering bring the newest conversation forward on partial failure.
                selected_ids = list(record.candidates)

            deleted_count = deleted_bytes = skipped_count = failed_count = unprocessed_count = 0
            stopped_reason: str | None = None
            audit_entries: list[dict[str, object]] = []

            for idx, cid in enumerate(selected_ids):
                cand = record.candidates[cid]
                ok, err_reason = safe_unlink_verified(scope.roots[cand.path], cand.path, cand.version, cand.meta_sha256)
                if ok:
                    deleted_count += 1
                    deleted_bytes += cand.size_bytes
                    audit_entries.append({'id': cid, 'provider': cand.provider, 'outcome': 'deleted', 'logical_bytes': cand.size_bytes})
                    continue

                reason = err_reason or 'candidate_modified_or_missing'
                if deleted_count == 0:
                    raise RuntimeError(f'{reason}: candidate changed or failed verification before deletion')

                stopped_reason = reason
                if reason == 'delete_failed':
                    failed_count += 1
                    outcome = 'failed'
                else:
                    skipped_count += 1
                    outcome = 'skipped'
                audit_entries.append({'id': cid, 'provider': cand.provider, 'outcome': outcome, 'reason': reason, 'logical_bytes': 0})
                for remaining_id in selected_ids[idx + 1 :]:
                    unprocessed_count += 1
                    skipped_count += 1
                    audit_entries.append(
                        {
                            'id': remaining_id,
                            'provider': record.candidates[remaining_id].provider,
                            'outcome': 'unprocessed',
                            'reason': 'stopped_after_mid_execution_change',
                            'logical_bytes': 0,
                        }
                    )
                break

        audit_event: dict[str, object] = {
            'observed_at': _iso_from_epoch(_now_epoch(self._clock())),
            'preview_id': record.preview_id,
            'agent': record.agent,
            'retention_days': record.policy.retention_days,
            'mode': record.policy.mode,
            'keep_last': record.policy.keep_last,
            'provider': record.policy.provider,
            'deleted_count': deleted_count,
            'deleted_bytes': deleted_bytes,
            'skipped_count': skipped_count,
            'failed_count': failed_count,
            'unprocessed_count': unprocessed_count,
            'stopped_reason': stopped_reason,
            'entries': audit_entries,
        }
        with self._lock:
            self._audit.append(audit_event)

        result: dict[str, object] = {
            'deleted_count': deleted_count,
            'deleted_bytes': deleted_bytes,
            'skipped_count': skipped_count,
            'failed_count': failed_count,
            'unprocessed_count': unprocessed_count,
            'bytes_note': 'logical_bytes_not_reclaimed_blocks',
            'audit': audit_entries,
        }
        if stopped_reason is not None:
            result['stopped_reason'] = stopped_reason
        return result

    def audit_entries(self) -> list[dict[str, object]]:
        with self._lock:
            return [dict(entry) for entry in self._audit]

    def _resolve_bound_project(self) -> ResourceProject:
        return resolve_project(self._project_root, str(self._project_root))

    def _review_scope(
        self, agent_name: str, policy: HistoryPolicy, now_epoch: float,
    ) -> tuple[ResourceProject, Path, _HistoryScope]:
        """Admit one agent review: stopped and idle project, then its verified scope for ``policy``."""
        project = self._resolve_bound_project()
        runtime_root = effective_runtime_root(project)
        require_stopped_and_idle_project(
            project,
            runtime_root,
            agent_name,
            inspect_daemon_fn=self._inspect_daemon_fn,
        )
        scope = self._evaluate_scope(
            project=project,
            runtime_root=runtime_root,
            agent_name=agent_name,
            cutoff_epoch=policy.cutoff(now_epoch),
            policy=policy,
        )
        if len(scope.eligible) > self._max_candidates and policy.mode == 'clear_all':
            raise RuntimeError('history_clear_limit: reduce history with age or count before clearing')
        return project, runtime_root, scope

    def _stage_preview(
        self, *, project: ResourceProject, runtime_root: Path, agent_name: str, policy: HistoryPolicy,
        scope: _HistoryScope, batch: list[TranscriptRecord], now_epoch: float,
    ) -> tuple[_PreviewRecord, dict[str, _PreviewCandidate]]:
        """Bind one verified batch to a short-lived single-use token that cleanup() consumes once."""
        candidates_by_id: dict[str, _PreviewCandidate] = {}
        for item in batch:
            meta_sha256 = scope.hashes[item.path]
            cid = f'cand-{secrets.token_urlsafe(12)}'
            candidates_by_id[cid] = _PreviewCandidate(
                candidate_id=cid,
                provider=item.provider,
                path=item.path,
                rel_path=item.rel_path,
                size_bytes=item.size_bytes,
                mtime=item.mtime,
                modified_at=_iso_from_epoch(item.mtime),
                version=item.version,
                meta_sha256=meta_sha256,
            )

        project_root, project_id, project_root_id, ccb_dir_id, runtime_root_id = _capture_binding(
            project, runtime_root
        )
        preview_id = f'prev-{secrets.token_urlsafe(18)}'
        record = _PreviewRecord(
            preview_id=preview_id,
            created_at_epoch=now_epoch,
            expires_at_epoch=now_epoch + self._preview_ttl_s,
            cutoff_epoch=policy.cutoff(now_epoch),
            project_root=project_root,
            project_id=project_id,
            project_root_id=project_root_id,
            ccb_dir_id=ccb_dir_id,
            runtime_root_id=runtime_root_id,
            agent=agent_name,
            policy=policy,
            protected_digest=scope.protected.snapshot_digest,
            lineage_digest=scope.evidence_digest,
            eligible_digest=_eligible_digest(scope.eligible),
            candidates=candidates_by_id,
        )

        with self._lock:
            self._evict_expired_locked(now_epoch)
            # A later review for the same agent supersedes even an unexpired clear-all token.
            for key in [key for key, rec in self._previews.items() if rec.agent == agent_name]:
                del self._previews[key]
            while len(self._previews) >= self._max_previews:
                oldest_key = min(self._previews, key=lambda key: self._previews[key].created_at_epoch)
                self._previews.pop(oldest_key, None)
            self._previews[preview_id] = record
        return record, candidates_by_id

    def _require_trusted_project(self) -> tuple[ResourceProject, Path]:
        project = self._resolve_bound_project()
        untrusted = project_untrusted_reason(project)
        if untrusted is not None:
            raise RuntimeError(f'{untrusted}: project identity is not trusted')
        return project, effective_runtime_root(project)

    def _verify_project_binding(self, record: _PreviewRecord) -> tuple[ResourceProject, Path]:
        project, runtime_root = self._require_trusted_project()
        binding = (record.project_root, record.project_id, record.project_root_id, record.ccb_dir_id,
                   record.runtime_root_id)
        if _binding_changed(binding, project, runtime_root):
            raise RuntimeError('project_binding_mismatch: project root or identity changed since preview')
        return project, runtime_root

    def _evaluate_scope(
        self,
        *,
        project: ResourceProject,
        runtime_root: Path,
        agent_name: str,
        cutoff_epoch: float | None,
        policy: HistoryPolicy,
    ) -> _HistoryScope:
        protected = collect_protected_references(project, runtime_root)
        pins = load_history_pins(project.ccb_dir)
        discover_errors: dict[str, int] = {}
        known_agents = discover_known_agents(runtime_root, protected, discover_errors)
        transcripts, pair_blocks, scan_errors, incomplete = scan_managed_transcripts(runtime_root, agent_filter=agent_name)
        for item in transcripts:
            known_agents.add(item.agent)
        if agent_name not in known_agents:
            raise ValueError('unknown_agent: agent not found in project')

        if agent_name in protected.hibernated_agents:
            raise RuntimeError('hibernation_reference_active: agent has active hibernation references')
        if agent_name in protected.corrupt_agents:
            raise RuntimeError('corrupt_session_binding: agent session or runtime metadata is corrupt')

        # Fail closed on ANY metadata/reference collection or scan error so unknown reverse references are never missed
        if protected.errors_by_reason:
            reason = next(iter(sorted(protected.errors_by_reason)))
            raise RuntimeError(f'{reason}: unable to rule out protected references across project metadata')
        if discover_errors:
            reason = next(iter(sorted(discover_errors)))
            raise RuntimeError(f'{reason}: unable to safely enumerate managed agents')
        if incomplete or scan_errors:
            reason = next(iter(sorted(scan_errors))) if scan_errors else 'scan_incomplete'
            raise RuntimeError(f'{reason}: managed transcript scan was incomplete')

        groups: dict[str, list[TranscriptRecord]] = defaultdict(list)
        for item in transcripts:
            if policy.includes(item.provider):
                groups[item.provider].append(item)
        if not groups:
            raise RuntimeError('missing_session_binding: no managed history')

        eligible: list[TranscriptRecord] = []
        hashes: dict[Path, str] = {}
        roots: dict[Path, Path] = {}
        activity: dict[Path, int] = {}
        newest: set[Path] = set()
        summary: dict[str, dict[str, object]] = {}
        rows: list[_ScopeRow] = []
        agent_pins = pins.get(agent_name, frozenset())
        evidence = hashlib.sha256()
        for provider, items in sorted(groups.items()):
            binding = protected.bindings_by_pair.get((agent_name, provider))
            reason = pair_blocks.get((agent_name, provider))
            if not binding or not binding.exists:
                reason = 'missing_session_binding'
            elif not binding.valid or binding.corrupt:
                reason = binding.block_reason or 'corrupt_session_binding'
            if not reason:
                try:
                    proof = verify_provider(items, binding, project.project_root, runtime_root)
                except RuntimeError as exc:
                    if provider == 'codex' or len(groups) == 1:
                        raise
                    reason = str(exc).split(':', 1)[0]
            if reason:
                summary[provider] = {'blocked_reason': reason, 'unverified_count': len(items)}
                for item in items:
                    key = session_key(project.project_id, agent_name, provider, item.rel_path)
                    rows.append(_ScopeRow(item, key, item.version.mtime_ns,
                                          'pinned' if key in agent_pins else 'unverified', False, False, None))
                continue
            evidence.update(f'{provider}:{proof.digest}'.encode())
            hashes.update(proof.hashes)
            roots.update(proof.roots)
            activity.update(proof.activity)
            latest, keep = proof.retention(items, policy.keep_last)
            newest.update(latest)
            protected_count = retained = 0
            start = len(eligible)
            for item in items:
                key = session_key(project.project_id, agent_name, provider, item.rel_path)
                if (key in agent_pins or item.version.nlink != 1 or item.path in proof.protected
                        or matches_protected_reference(item, protected, resolved_session_id=proof.ids[item.path])):
                    status = 'pinned' if key in agent_pins else 'protected'
                    protected_count += 1
                elif item.path in keep or (cutoff_epoch is not None and max(
                        item.mtime, activity[item.path] / 1e9) >= cutoff_epoch):
                    status = 'retained'
                    retained += 1
                else:
                    status = 'eligible'
                    eligible.append(item)
                rows.append(_ScopeRow(item, key, activity[item.path], status, item.path in newest,
                                      item.path == proof.bound, hashes[item.path]))
            summary[provider] = {
                'protected_count': protected_count,
                'retained_count': retained,
                'candidate_count': len(eligible) - start,
            }
        if not roots:
            reason = next(iter(summary.values()))['blocked_reason']
            raise RuntimeError(f'{reason}: no verified history group')
        eligible.sort(key=lambda item: (item.path in newest, activity[item.path], item.rel_path))
        evidence.update(repr(summary).encode())
        rows.sort(key=lambda row: (row.item.provider, -row.activity_ns, row.item.rel_path))
        return _HistoryScope(protected, evidence.hexdigest(), hashes, roots, summary, eligible,
                             sum(map(len, groups.values())), newest, tuple(rows), pins)

    def _evict_expired_locked(self, now_epoch: float) -> None:
        for key in [k for k, rec in self._previews.items() if now_epoch > rec.expires_at_epoch]:
            self._previews.pop(key, None)


def _scan_provider_block_reason(
    *,
    agent: str,
    provider: str,
    project_block: str | None,
    runtime_info,
    agent_hibernated: bool,
    protected,
    pair_blocks: dict[tuple[str, str], str],
) -> str | None:
    if project_block is not None:
        return project_block
    if runtime_info.corrupt:
        return runtime_info.block_reason or 'agent_state_corrupt'
    if agent_hibernated:
        return 'hibernation_reference_active'
    if runtime_info.active or runtime_info.status != 'unmounted':
        return runtime_info.block_reason or 'agent_active'
    if protected.errors_by_reason:
        return next(iter(sorted(protected.errors_by_reason)))
    if provider in protected.corrupt_providers or agent in protected.corrupt_agents:
        return 'corrupt_session_binding'
    pair_block = pair_blocks.get((agent, provider))
    if pair_block is not None:
        return pair_block
    binding = protected.bindings_by_pair.get((agent, provider))
    if binding is None or not binding.exists:
        return 'missing_session_binding'
    if binding.corrupt or not binding.valid:
        return binding.block_reason or 'corrupt_session_binding'
    return None


def _agent_window_blocked_reason(
    *,
    providers: list[str],
    project_block: str | None,
    runtime_info,
    agent_hibernated: bool,
    pair_block_reason: dict[str, str | None],
) -> str | None:
    if project_block is not None:
        return project_block
    if runtime_info.block_reason is not None:
        return runtime_info.block_reason
    if agent_hibernated:
        return 'hibernation_reference_active'
    if not providers:
        return None
    return pair_block_reason[providers[0]] if all(pair_block_reason.values()) else None


_ProjectBinding = tuple[Path, str, tuple[int, int], tuple[int, int], tuple[int, int]]


def _capture_binding(project: ResourceProject, runtime_root: Path) -> _ProjectBinding:
    project_root_id = dir_identity(project.project_root)
    ccb_dir_id = dir_identity(project.ccb_dir)
    runtime_root_id = dir_identity(runtime_root)
    if project_root_id is None or ccb_dir_id is None or runtime_root_id is None or not project.project_id:
        raise RuntimeError('project_binding_mismatch: unable to bind project entity identity')
    return project.project_root, project.project_id, project_root_id, ccb_dir_id, runtime_root_id


def _binding_changed(binding: _ProjectBinding, project: ResourceProject, runtime_root: Path) -> bool:
    project_root, project_id, project_root_id, ccb_dir_id, runtime_root_id = binding
    return (
        project.project_root != project_root
        or project.project_id != project_id
        or dir_identity(project.project_root) != project_root_id
        or dir_identity(project.ccb_dir) != ccb_dir_id
        or dir_identity(runtime_root) != runtime_root_id
    )


def _eligible_digest(eligible: list[TranscriptRecord]) -> str:
    return hashlib.sha256('\n'.join(f'{item.rel_path}:{item.version}' for item in eligible).encode('utf-8')).hexdigest()


def _validate_preview_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or any(ord(ch) < 32 for ch in value):
        raise ValueError('invalid_preview_id: preview_id must be a non-empty string')
    return value.strip()


def _validate_candidate_ids(value: object) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError('invalid_candidate_ids: ids must be a non-empty list of candidate ids')
    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > 256 or any(ord(ch) < 32 for ch in item):
            raise ValueError('invalid_candidate_ids: each candidate id must be a non-empty string')
        cleaned = item.strip()
        if cleaned in seen:
            raise ValueError('invalid_candidate_ids: duplicate candidate ids are not allowed')
        seen.add(cleaned)
        result.append(cleaned)
    return result


def _merge_errors(target: dict[str, int], source: dict[str, int]) -> None:
    for key, count in source.items():
        target[key] = target.get(key, 0) + int(count)


def _now_epoch(value: datetime | float) -> float:
    if isinstance(value, datetime):
        return (value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)).timestamp()
    return float(value)


def _iso_from_epoch(value: float) -> str:
    return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat().replace('+00:00', 'Z')


__all__ = [
    'ALLOWED_HISTORY_RETENTION_DAYS',
    'AUDIT_MAX_ENTRIES',
    'DEFAULT_HISTORY_RETENTION_DAYS',
    'HISTORY_WINDOW_DAYS',
    'HistoryManager',
    'PREVIEW_MAX_CANDIDATES',
    'PREVIEW_MAX_ENTRIES',
    'PREVIEW_TTL_SECONDS',
]
