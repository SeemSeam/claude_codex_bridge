from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from types import SimpleNamespace
from typing import Callable

from cli.kill_runtime.processes import is_pid_alive
from cli.services.daemon import inspect_daemon
from provider_core.registry_runtime.builtin_backends import CORE_PROVIDER_NAMES, OPTIONAL_PROVIDER_NAMES
from resource_usage.discovery import ResourceProject
from storage.paths import PathLayout

DEFAULT_HISTORY_RETENTION_DAYS = 30
ALLOWED_HISTORY_RETENTION_DAYS = frozenset({7, 30, 90})
HISTORY_WINDOW_DAYS = (7, 30, 90)

ALL_MANAGED_PROVIDERS = frozenset({
    'codex', 'omp', 'claude', 'gemini', 'droid', 'kimi', 'grok', 'deepseek', 'agy', 'pi',
})
_CONTROL_PROVIDERS = frozenset(CORE_PROVIDER_NAMES + OPTIONAL_PROVIDER_NAMES)

MAX_CODEX_META_LINE_BYTES = 64 * 1024
MAX_CODEX_META_SCAN_FILES = 2000
MAX_SCAN_ENTRIES_PER_PROVIDER = 50_000
MAX_METADATA_FILE_BYTES = 2 * 1024 * 1024

_CONTROL_SESSION_RE = re.compile(r'^\.(?P<provider>[^-]+)-(?P<agent>.+)-session$')
_AGENT_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')
_RESUME_ARG_RE = re.compile(r'''(?:--(?:resume|session(?:-id)?|conversation)|\bresume)(?:\s+|=)(?:"([^"]+)"|'([^']+)'|([^\s;&|]+))''')

_TERMINAL_JOB_STATUSES = frozenset({'completed', 'cancelled', 'failed', 'incomplete'})
_TERMINAL_CALLBACK_STATES = frozenset({'done', 'failed', 'timed_out'})
_TERMINAL_FOLLOWUP_STATUSES = frozenset({'injected', 'rejected', 'too_late', 'terminal'})
_STOPPED_AGENT_STATES = frozenset({'', 'stopped', 'unmounted', 'exited', 'offline', 'dead'})
_STOPPED_PANE_STATES = frozenset({'', 'dead', 'stopped', 'unmounted', 'exited', 'missing', 'none'})
_ACTIVE_AGENT_STATES = frozenset({'starting', 'idle', 'busy', 'running', 'hibernated', 'quiescing', 'waking'})
_ACTIVE_LIFECYCLE_STATES = frozenset(
    {'resident', 'mounted', 'running', 'starting', 'busy', 'idle', 'hibernated', 'quiescing', 'waking'}
)
_IDLE_DRAIN_STATES = frozenset({'', 'idle', 'completed', 'done'})
_HIBERNATION_TOKENS = ('hibernat', 'sleep', 'waking', 'quiesc')
_IGNORED_ID_KEYS = frozenset({'ccb_session_id', 'launch_session_id', 'project_id', 'ccb_project_id'})
_ID_EXACT_KEYS = frozenset(
    {
        'session_id', 'session_ref', 'last_checkpoint', 'forked_from_id',
        'parent_thread_id', 'parent_session_id', 'parent_id', 'thread_id',
        'native_session_id', 'resume_session_id', 'hibernated_session_id',
        'last_trusted_session_id',
    }
)
_PATH_EXACT_KEYS = frozenset(
    {
        'session_file', 'session_path', 'native_session_path', 'resume_session_path',
        'hibernated_session_path', 'last_trusted_session_path', 'transcript_path', 'log_path',
    }
)
_CMD_KEYS = frozenset({'start_cmd', *(f'{provider}_start_cmd' for provider in ALL_MANAGED_PROVIDERS)})
_RESIDENCY_GUARD_FILENAME = 'residency-guard.json'


@dataclass(frozen=True)
class FileVersion:
    dev: int
    ino: int
    size: int
    mtime_ns: int
    ctime_ns: int
    nlink: int


@dataclass(frozen=True)
class TranscriptRecord:
    agent: str
    provider: str
    path: Path
    rel_path: str
    size_bytes: int
    mtime: float
    version: FileVersion


@dataclass(frozen=True)
class AgentRuntimeInfo:
    status: str
    active: bool
    hibernated: bool
    corrupt: bool
    block_reason: str | None


@dataclass(frozen=True)
class ControlBindingInfo:
    exists: bool
    valid: bool
    corrupt: bool
    block_reason: str | None
    session_id: str
    session_path: Path | None
    session_root: Path | None
    payload: dict[str, object] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ProtectedReferences:
    paths_global: frozenset[Path]
    ids_by_provider: dict[str, frozenset[str]]
    ids_global: frozenset[str]
    bindings_by_pair: dict[tuple[str, str], ControlBindingInfo]
    corrupt_providers: frozenset[str]
    corrupt_agents: frozenset[str]
    hibernated_agents: frozenset[str]
    errors_by_reason: dict[str, int]
    snapshot_digest: str


@dataclass(frozen=True)
class CodexLineageAnalysis:
    ok: bool
    block_reason: str | None
    session_ids_by_path: dict[Path, str]
    meta_digests_by_path: dict[Path, str]
    protected_paths: frozenset[Path]
    archive_digest: str


def supports_safe_dir_fd_unlink() -> bool:
    supports_dir_fd = getattr(os, 'supports_dir_fd', set())
    supports_follow = getattr(os, 'supports_follow_symlinks', set())
    return (
        hasattr(os, 'O_NOFOLLOW')
        and hasattr(os, 'O_DIRECTORY')
        and os.open in supports_dir_fd
        and os.stat in supports_dir_fd
        and os.unlink in supports_dir_fd
        and os.stat in supports_follow
    )


def effective_runtime_root(project: ResourceProject) -> Path:
    for kind, root in project.roots:
        if kind == 'runtime':
            return Path(root)
    return Path(project.ccb_dir)


def project_untrusted_reason(project: ResourceProject) -> str | None:
    if project.trusted:
        return None
    identity_status = str(getattr(project, 'identity_status', '') or '').strip().lower()
    if identity_status in {'missing', 'conflict', 'relocated'}:
        return f'project_identity_{identity_status}'
    if identity_status in {'corrupt', 'symlink', 'stale'}:
        return 'project_identity_untrusted'
    runtime_status = str(getattr(project, 'runtime_status', '') or '').strip().lower()
    if runtime_status not in {'in_project', 'ok', ''}:
        return 'project_runtime_untrusted'
    return 'project_identity_untrusted'


def normalize_agent_name_strict(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError('invalid_agent: agent must be a non-empty agent identifier')
    text = value.strip().lower()
    if not text or text == 'all' or not _AGENT_NAME_RE.fullmatch(text):
        raise ValueError('invalid_agent: agent must be a single valid agent identifier')
    return text


def validate_retention_days(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value not in ALLOWED_HISTORY_RETENTION_DAYS:
        raise ValueError('invalid_retention_days: retention_days must be one of 7, 30, 90')
    return value


def dir_identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return None
    return (int(st.st_dev), int(st.st_ino))


def is_symlink_lstat(path: Path) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except OSError:
        return False


def lexical_path(value: Path | str) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(value))))


def check_no_symlink_between(root: Path, target: Path) -> bool:
    root_abs = lexical_path(root)
    target_abs = lexical_path(target)
    try:
        rel = target_abs.relative_to(root_abs)
        root_st = os.lstat(root_abs)
    except (ValueError, OSError):
        return False
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        return False
    current = root_abs
    for part in rel.parts:
        current = current / part
        try:
            if stat.S_ISLNK(os.lstat(current).st_mode):
                return False
        except OSError:
            return False
    try:
        target_abs.resolve().relative_to(root_abs.resolve())
    except (OSError, ValueError):
        return False
    return True


def _stat_version(st: os.stat_result) -> FileVersion:
    return FileVersion(
        dev=int(st.st_dev),
        ino=int(st.st_ino),
        size=int(st.st_size),
        mtime_ns=int(st.st_mtime_ns),
        ctime_ns=int(st.st_ctime_ns),
        nlink=int(st.st_nlink),
    )


def _record_error(errors: dict[str, int], reason: str) -> None:
    errors[reason] = errors.get(reason, 0) + 1


def _validate_intermediate_dir(root: Path, target_dir: Path) -> tuple[str, os.stat_result | None]:
    root_abs = lexical_path(root)
    target_abs = lexical_path(target_dir)
    try:
        rel = target_abs.relative_to(root_abs)
    except ValueError:
        return 'error', None
    current = root_abs
    for step in (None, *rel.parts):
        if step is not None:
            current = current / step
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return 'missing', None
        except OSError:
            return 'error', None
        if stat.S_ISLNK(st.st_mode):
            return 'symlink', None
        if not stat.S_ISDIR(st.st_mode):
            return 'not_dir', None
    return 'ok', st


def _require_safe_dir_or_missing(root: Path, target_dir: Path, *, error_code: str = 'pending_jobs_exist') -> bool:
    """Return True if target_dir exists as a symlink-free real directory, False if missing; fail closed otherwise."""
    status, _st = _validate_intermediate_dir(root, target_dir)
    if status == 'missing':
        return False
    if status == 'symlink':
        raise RuntimeError('symlink_detected: managed state directory or parent is a symlink')
    if status != 'ok':
        raise RuntimeError(f'{error_code}: managed state directory is invalid or unreadable')
    return True


def _provider_transcript_roots(provider_state_dir: Path, provider: str) -> tuple[tuple[Path, str], ...]:
    home = provider_state_dir / 'home'
    table: dict[str, tuple[tuple[Path, str], ...]] = {
        'codex': ((home / 'sessions', 'codex_rollout'),),
        'omp': (
            (provider_state_dir / 'sessions', 'jsonl'),
            (provider_state_dir / 'data' / 'omp' / 'sessions', 'jsonl'),
            (home / '.omp' / 'agent' / 'sessions', 'jsonl'),
            (home / '.omp' / 'sessions', 'jsonl'),
        ),
        'claude': ((home / '.claude' / 'projects', 'jsonl'),),
        'gemini': ((home / '.gemini' / 'tmp', 'gemini_chat'),),
        'droid': ((home / 'sessions', 'jsonl'), (home / '.factory' / 'sessions', 'jsonl')),
        'kimi': tuple((root / 'sessions', 'kimi_wire') for root in (
            home / '.kimi', home / '.kimi-code', home / '.kimi' / 'share', home,
        )),
        'grok': ((home / '.grok' / 'sessions', 'grok_updates'),),
        'deepseek': ((home / '.deepcode' / 'projects', 'jsonl'),),
        'agy': tuple((root, 'agy_transcript') for root in (
            home / '.gemini' / 'antigravity-cli' / 'brain', home / '.antigravity' / 'brain',
            home / '.cache' / 'antigravity-cli', home / '.system_generated' / 'logs',
        )),
        'pi': ((provider_state_dir / 'sessions', 'jsonl'), (home / '.pi' / 'agent' / 'sessions', 'jsonl')),
    }
    return table.get(provider, ())


def _matches_transcript_kind(path: Path, rel_parts: tuple[str, ...], kind: str) -> bool:
    if not rel_parts:
        return False
    name = rel_parts[-1]
    suffix = path.suffix.lower()
    if kind == 'codex_rollout':
        return suffix == '.jsonl' and name.startswith('rollout-')
    if kind == 'jsonl':
        return suffix == '.jsonl'
    if kind == 'gemini_chat':
        return len(rel_parts) >= 3 and rel_parts[-2] == 'chats' and name.startswith('session-') and suffix == '.json'
    if kind == 'kimi_wire':
        return name == 'wire.jsonl'
    if kind == 'grok_updates':
        return name == 'updates.jsonl'
    if kind == 'agy_transcript':
        return (
            '.system_generated' in path.parts
            and path.parent.name == 'logs'
            and name.startswith('transcript')
            and suffix == '.jsonl'
        )
    return False


def scan_managed_transcripts(
    runtime_root: Path,
    *,
    agent_filter: str | None = None,
) -> tuple[list[TranscriptRecord], dict[tuple[str, str], str], dict[str, int], bool]:
    """Scan ONLY managed provider transcript roots via bounded lstat/scandir; never reads bodies."""
    transcripts: list[TranscriptRecord] = []
    pair_blocks: dict[tuple[str, str], str] = {}
    errors: dict[str, int] = {}
    incomplete = False

    agents_dir = runtime_root / 'agents'
    agents_status, _ = _validate_intermediate_dir(runtime_root, agents_dir)
    if agents_status == 'missing':
        return transcripts, pair_blocks, errors, False
    if agents_status != 'ok':
        _record_error(errors, 'symlink_detected' if agents_status == 'symlink' else 'scan_io_error')
        return transcripts, pair_blocks, errors, True

    agent_dirs: list[tuple[str, Path]] = []
    if agent_filter is not None:
        status, _ = _validate_intermediate_dir(agents_dir, agents_dir / agent_filter)
        if status == 'ok':
            agent_dirs.append((agent_filter, agents_dir / agent_filter))
        elif status != 'missing':
            reason = 'symlink_detected' if status == 'symlink' else 'scan_incomplete'
            _record_error(errors, reason)
            pair_blocks[(agent_filter, 'codex')] = reason
            incomplete = True
    else:
        try:
            with os.scandir(agents_dir) as it:
                for entry in sorted(it, key=lambda item: item.name):
                    if entry.is_symlink():
                        _record_error(errors, 'symlink_detected')
                        incomplete = True
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    name = entry.name.strip().lower()
                    if _AGENT_NAME_RE.fullmatch(name):
                        agent_dirs.append((name, Path(entry.path)))
        except OSError:
            _record_error(errors, 'scan_io_error')
            return transcripts, pair_blocks, errors, True

    for agent_name, agent_dir in agent_dirs:
        ps_root = agent_dir / 'provider-state'
        ps_status, _ = _validate_intermediate_dir(agent_dir, ps_root)
        if ps_status not in {'ok', 'missing'}:
            reason = 'symlink_detected' if ps_status == 'symlink' else 'scan_incomplete'
            _record_error(errors, reason)
            pair_blocks[(agent_name, 'codex')] = reason
            incomplete = True
            continue
        try:
            provider_dirs = []
            if ps_status == 'ok':
                with os.scandir(ps_root) as it:
                    provider_dirs = sorted(Path(entry.path) for entry in it)
            # Agy's local fallback uses provider-runtime, not provider-state. Never follow
            # an externally configured Windows home, even if mentioned in start_cmd.
            provider_dirs.append(agent_dir / 'provider-runtime' / 'agy')
        except OSError:
            _record_error(errors, 'scan_io_error')
            pair_blocks[(agent_name, 'codex')] = 'scan_incomplete'
            incomplete = True
            continue

        for provider_dir in provider_dirs:
            provider = provider_dir.name
            if provider not in ALL_MANAGED_PROVIDERS:
                continue
            status, _ = _validate_intermediate_dir(agent_dir, provider_dir)
            if status == 'missing':
                continue
            if status == 'symlink':
                _record_error(errors, 'symlink_detected')
                pair_blocks.setdefault((agent_name, provider), 'symlink_detected')
                incomplete = True
                continue
            if status != 'ok':
                _record_error(errors, 'scan_incomplete')
                incomplete = True
                continue
            seen_files: set[tuple[int, int]] = set()
            entry_budget = 0
            for root_dir, kind in _provider_transcript_roots(provider_dir, provider):
                r_status, root_st = _validate_intermediate_dir(provider_dir, root_dir)
                if r_status == 'missing':
                    continue
                if r_status != 'ok' or root_st is None:
                    reason = 'symlink_detected' if r_status == 'symlink' else 'scan_incomplete'
                    _record_error(errors, reason)
                    pair_blocks.setdefault((agent_name, provider), reason)
                    incomplete = True
                    continue

                root_dev = int(root_st.st_dev)
                seen_dirs: set[tuple[int, int]] = {(root_dev, int(root_st.st_ino))}
                stack: list[Path] = [root_dir]
                while stack:
                    current_dir = stack.pop()
                    try:
                        with os.scandir(current_dir) as dir_it:
                            children = sorted(dir_it, key=lambda item: item.name)
                    except PermissionError:
                        _record_error(errors, 'permission_denied')
                        pair_blocks.setdefault((agent_name, provider), 'scan_incomplete')
                        incomplete = True
                        continue
                    except OSError:
                        _record_error(errors, 'scan_io_error')
                        pair_blocks.setdefault((agent_name, provider), 'scan_incomplete')
                        incomplete = True
                        continue

                    for child in children:
                        entry_budget += 1
                        if entry_budget > MAX_SCAN_ENTRIES_PER_PROVIDER:
                            _record_error(errors, 'scan_limit_exceeded')
                            pair_blocks.setdefault((agent_name, provider), 'scan_incomplete')
                            incomplete = True
                            stack.clear()
                            break
                        try:
                            st = child.stat(follow_symlinks=False)
                        except OSError:
                            _record_error(errors, 'scan_io_error')
                            pair_blocks.setdefault((agent_name, provider), 'scan_incomplete')
                            incomplete = True
                            continue
                        if stat.S_ISLNK(st.st_mode):
                            _record_error(errors, 'symlink_detected')
                            pair_blocks.setdefault((agent_name, provider), 'symlink_detected')
                            incomplete = True
                            continue
                        if stat.S_ISDIR(st.st_mode):
                            if int(st.st_dev) != root_dev:
                                _record_error(errors, 'cross_device_mount')
                                pair_blocks.setdefault((agent_name, provider), 'scan_incomplete')
                                incomplete = True
                                continue
                            dir_key = (int(st.st_dev), int(st.st_ino))
                            if dir_key not in seen_dirs:
                                seen_dirs.add(dir_key)
                                stack.append(Path(child.path))
                            continue
                        if not stat.S_ISREG(st.st_mode):
                            continue
                        child_path = Path(child.path)
                        try:
                            rel = child_path.relative_to(root_dir)
                        except ValueError:
                            continue
                        if not _matches_transcript_kind(child_path, rel.parts, kind):
                            continue
                        file_key = (int(st.st_dev), int(st.st_ino))
                        if file_key in seen_files:
                            continue
                        seen_files.add(file_key)
                        transcripts.append(
                            TranscriptRecord(
                                agent=agent_name,
                                provider=provider,
                                path=child_path,
                                rel_path=child_path.relative_to(agent_dir).as_posix(),
                                size_bytes=int(st.st_size),
                                mtime=float(st.st_mtime),
                                version=_stat_version(st),
                            )
                        )

    return transcripts, pair_blocks, errors, incomplete


def discover_known_agents(runtime_root: Path, protected: ProtectedReferences, errors: dict[str, int]) -> set[str]:
    names: set[str] = set()
    agents_dir = runtime_root / 'agents'
    status, _ = _validate_intermediate_dir(runtime_root, agents_dir)
    if status == 'ok':
        try:
            with os.scandir(agents_dir) as it:
                for entry in it:
                    if entry.is_symlink():
                        _record_error(errors, 'symlink_detected')
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        name = entry.name.strip().lower()
                        if _AGENT_NAME_RE.fullmatch(name):
                            names.add(name)
        except OSError:
            _record_error(errors, 'scan_io_error')
    elif status not in {'missing', 'ok'}:
        _record_error(errors, 'symlink_detected' if status == 'symlink' else 'scan_io_error')
    for agent_name, _provider in protected.bindings_by_pair:
        if _AGENT_NAME_RE.fullmatch(agent_name):
            names.add(agent_name)
    return names


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('ambiguous JSON key')
    return obj


def _safe_read_json_mapping(path: Path) -> tuple[str, dict[str, object] | None, bytes, os.stat_result | None]:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return 'missing', None, b'', None
    except OSError:
        return 'unreadable', None, b'', None
    if stat.S_ISLNK(st.st_mode):
        return 'symlink', None, b'', st
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or int(st.st_size) > MAX_METADATA_FILE_BYTES:
        return 'corrupt', None, b'', st
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return 'missing', None, b'', None
    except OSError:
        return 'unreadable', None, b'', st
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or _stat_version(st) != _stat_version(fst):
            return 'corrupt', None, b'', fst
        chunks: list[bytes] = []
        remaining = MAX_METADATA_FILE_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b''.join(chunks)
        if len(raw) != fst.st_size or _stat_version(os.fstat(fd)) != _stat_version(fst):
            return 'corrupt', None, b'', fst
    except OSError:
        return 'unreadable', None, b'', st
    finally:
        os.close(fd)
    try:
        payload = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return 'corrupt', None, raw, fst
    return ('ok', payload, raw, fst) if isinstance(payload, dict) else ('corrupt', None, raw, fst)


def _collect_nested_references(
    obj: object,
    *,
    paths_out: set[Path],
    ids_out: set[str],
    hibernation_flag: list[bool],
    depth: int = 0,
) -> None:
    if depth > 8:
        hibernation_flag[0] = True  # Too deep to rule out a recovery reference.
        return
    if isinstance(obj, dict):
        for raw_key, raw_val in obj.items():
            key = str(raw_key or '').strip().lower()
            if any(tok in key for tok in _HIBERNATION_TOKENS):
                if (isinstance(raw_val, bool) and raw_val) or (isinstance(raw_val, str) and raw_val.strip()) or (isinstance(raw_val, (dict, list)) and raw_val):
                    hibernation_flag[0] = True
            if isinstance(raw_val, (dict, list)):
                _collect_nested_references(raw_val, paths_out=paths_out, ids_out=ids_out, hibernation_flag=hibernation_flag, depth=depth + 1)
                continue
            if not isinstance(raw_val, str):
                continue
            val = raw_val.strip()
            if not val:
                continue
            if key in _CMD_KEYS:
                for match in _RESUME_ARG_RE.finditer(val):
                    target = next(part for part in match.groups() if part).strip()
                    if target.startswith('/'):
                        paths_out.add(lexical_path(target))
                    else:
                        ids_out.add(target)
            elif key in _PATH_EXACT_KEYS or key.endswith(('_session_path', '_resume_session_path', '_transcript_path', '_session_file')):
                paths_out.add(lexical_path(val))
            elif key not in _IGNORED_ID_KEYS and (key in _ID_EXACT_KEYS or key.endswith(('_session_id', '_thread_id', '_checkpoint_id', '_conversation_id', '_conversation_uuid'))):
                ids_out.add(val)
    elif isinstance(obj, list):
        if len(obj) > 500:
            hibernation_flag[0] = True
            return
        for item in obj[:500]:
            if isinstance(item, (dict, list)):
                _collect_nested_references(item, paths_out=paths_out, ids_out=ids_out, hibernation_flag=hibernation_flag, depth=depth + 1)


def _validate_codex_binding(
    payload: dict[str, object],
    *,
    agent: str,
    project: ResourceProject,
    runtime_root: Path,
) -> ControlBindingInfo:
    def _invalid(reason: str, sid: str = '', spath: Path | None = None, sroot: Path | None = None, *, corrupt: bool = True) -> ControlBindingInfo:
        return ControlBindingInfo(True, False, corrupt, reason, sid, spath, sroot)

    recorded_agent = str(payload.get('agent_name') or '').strip().lower()
    if not recorded_agent or recorded_agent != agent:
        return _invalid('corrupt_session_binding')
    recorded_project_id = str(payload.get('ccb_project_id') or '').strip()
    if not recorded_project_id or (project.project_id and recorded_project_id != project.project_id):
        return _invalid('corrupt_session_binding')

    session_id = str(payload.get('codex_session_id') or '').strip()
    raw_session_path = str(payload.get('codex_session_path') or '').strip()
    if not session_id or not raw_session_path:
        return _invalid('missing_session_binding', session_id, lexical_path(raw_session_path) if raw_session_path else None, corrupt=False)

    expected_sessions_root = lexical_path(runtime_root / 'agents' / agent / 'provider-state' / 'codex' / 'home' / 'sessions')
    raw_session_root = str(payload.get('codex_session_root') or '').strip()
    session_root = lexical_path(raw_session_root) if raw_session_root else None
    if session_root is not None and session_root != expected_sessions_root:
        return _invalid('corrupt_session_binding', session_id, lexical_path(raw_session_path), session_root)
    if _validate_intermediate_dir(runtime_root, expected_sessions_root)[0] != 'ok':
        return _invalid('corrupt_session_binding')

    bound_path = lexical_path(raw_session_path)
    if not check_no_symlink_between(expected_sessions_root, bound_path):
        return _invalid('corrupt_session_binding', session_id, bound_path, session_root)
    try:
        st = os.lstat(bound_path)
    except OSError:
        return _invalid('corrupt_session_binding', session_id, bound_path, session_root)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return _invalid('corrupt_session_binding', session_id, bound_path, session_root)

    return ControlBindingInfo(True, True, False, None, session_id, bound_path, session_root)


def _native_control(payload: dict[str, object], agent: str, provider: str,
                    project: ResourceProject, runtime_root: Path) -> ControlBindingInfo:
    agent_dir = runtime_root / 'agents' / agent
    runtime = agent_dir / 'provider-runtime' / provider
    state = agent_dir / 'provider-state' / provider
    sid = payload.get(f'{provider}_session_id')
    path = payload.get(f'{provider}_session_path')
    reason = None
    if (payload.get('agent_name') != agent or not project.project_id
            or payload.get('ccb_project_id') != project.project_id
            or payload.get('provider', provider) != provider
            or payload.get('project_root', str(project.project_root)) != str(project.project_root)
            or payload.get('runtime_dir', str(runtime)) != str(runtime)
            or payload.get(f'{provider}_state_dir', str(state)) != str(state)):
        reason = 'corrupt_session_binding'
    elif provider in {'deepseek', 'grok', 'agy'} and not path:
        launch = payload.get('ccb_session_id')
        work, command = payload.get('work_dir'), payload.get('start_cmd')
        if (not isinstance(launch, str) or not launch.strip() or payload.get('runtime_dir') != str(runtime)
                or not isinstance(command, str) or not command.strip()
                or not isinstance(work, str) or not Path(work).is_absolute() or '..' in Path(work).parts
                or not (Path(work).is_relative_to(project.project_root) or (
                    payload.get('project_root') == str(project.project_root) and work == payload.get('workspace_path')))
                or (provider != 'agy' and payload.get(f'{provider}_home') != str(state / 'home'))):
            reason = 'missing_session_binding'
    elif not (provider in {'omp', 'pi'} and payload.get(f'{provider}_completion_event_log')):
        if not isinstance(sid, str) or not sid.strip() or not isinstance(path, str) or not path.strip():
            reason = 'missing_session_binding'
    return ControlBindingInfo(True, reason is None, reason == 'corrupt_session_binding', reason,
                              sid if isinstance(sid, str) else '', Path(path) if isinstance(path, str) and path else None,
                              state, payload if reason is None else None)


def _retained_residency_guards(agent_dir: Path) -> tuple[str | None, list[tuple[str, dict[str, object]]]]:
    """Guards under ``provider-state/<provider>/`` that still bind a worker's native session.

    A residency supervisor records the session it owns in ``residency-guard.json`` independently of
    the daemon's ``hibernation.json``, and nothing removes the file. A guard that binds a session
    names history a later launch restores, so it counts as a hibernation reference.

    Returns ``(error_reason, guards)``: ``error_reason`` is set when a guard or its directory cannot
    be inspected and a binding cannot be ruled out; ``guards`` lists ``(provider, payload)`` of every
    readable guard whose ``session_id`` or ``checkpoint`` is bound.
    """
    guards: list[tuple[str, dict[str, object]]] = []
    error: str | None = None
    state_dir = agent_dir / 'provider-state'
    status, _ = _validate_intermediate_dir(agent_dir, state_dir)
    if status == 'missing':
        return None, guards
    if status != 'ok':
        return 'symlink_detected' if status == 'symlink' else 'agent_state_corrupt', guards
    try:
        with os.scandir(state_dir) as it:
            provider_entries = sorted(it, key=lambda item: item.name)
    except OSError:
        return 'agent_state_corrupt', guards
    for entry in provider_entries:
        if entry.is_symlink():
            error = error or 'symlink_detected'
            continue
        if not entry.is_dir(follow_symlinks=False):
            continue
        g_status, payload, _, _ = _safe_read_json_mapping(Path(entry.path) / _RESIDENCY_GUARD_FILENAME)
        if g_status == 'missing':
            continue
        if g_status == 'symlink':
            error = error or 'symlink_detected'
        elif g_status != 'ok' or payload is None:
            error = error or 'agent_state_corrupt'
        elif payload.get('session_id') is not None or payload.get('checkpoint') is not None:
            guards.append((entry.name, payload))
    return error, guards


def collect_protected_references(project: ResourceProject, runtime_root: Path) -> ProtectedReferences:
    paths_global: set[Path] = set()
    ids_by_provider: dict[str, set[str]] = defaultdict(set)
    ids_global: set[str] = set()
    bindings_by_pair: dict[tuple[str, str], ControlBindingInfo] = {}
    corrupt_providers: set[str] = set()
    corrupt_agents: set[str] = set()
    hibernated_agents: set[str] = set()
    errors: dict[str, int] = {}
    digest_parts: list[str] = []

    session_roots: list[Path] = [Path(project.ccb_dir)]
    if lexical_path(runtime_root) != lexical_path(project.ccb_dir):
        session_roots.append(runtime_root)

    for root in session_roots:
        try:
            with os.scandir(root) as it:
                entries = sorted(it, key=lambda item: item.name)
        except OSError:
            _record_error(errors, 'scan_io_error')
            continue
        for entry in entries:
            match = _CONTROL_SESSION_RE.match(entry.name)
            if not match:
                continue
            provider = match.group('provider').strip().lower()
            agent = match.group('agent').strip().lower()
            if provider not in _CONTROL_PROVIDERS or not _AGENT_NAME_RE.fullmatch(agent):
                _record_error(errors, 'corrupt_session_binding')
                continue
            if (agent, provider) in bindings_by_pair:
                _record_error(errors, 'corrupt_session_binding')
            status, payload, raw, st = _safe_read_json_mapping(Path(entry.path))
            digest_parts.append(
                f'session:{entry.name}:{status}:{_stat_version(st) if st else None}:{hashlib.sha256(raw).hexdigest()}'
            )
            if status != 'ok' or payload is None:
                reason = 'symlink_detected' if status == 'symlink' else 'corrupt_session_binding'
                _record_error(errors, reason)
                corrupt_providers.add(provider)
                corrupt_agents.add(agent)
                bindings_by_pair[(agent, provider)] = ControlBindingInfo(True, False, True, reason, '', None, None)
                continue

            hib_flag = [False]
            _collect_nested_references(payload, paths_out=paths_global, ids_out=ids_by_provider[provider], hibernation_flag=hib_flag)
            if hib_flag[0]:
                hibernated_agents.add(agent)
                payload_agent = str(payload.get('agent_name') or '').strip().lower()
                if payload_agent:
                    hibernated_agents.add(payload_agent)

            if provider == 'codex':
                info = _validate_codex_binding(payload, agent=agent, project=project, runtime_root=runtime_root)
                bindings_by_pair[(agent, provider)] = info
                if info.corrupt:
                    _record_error(errors, info.block_reason or 'corrupt_session_binding')
                    corrupt_providers.add(provider)
            else:
                info = _native_control(payload, agent, provider, project, runtime_root)
                bindings_by_pair[(agent, provider)] = info

    agents_dir = runtime_root / 'agents'
    agents_status, _ = _validate_intermediate_dir(runtime_root, agents_dir)
    if agents_status not in {'ok', 'missing'}:
        _record_error(errors, 'symlink_detected' if agents_status == 'symlink' else 'scan_io_error')
    elif agents_status == 'ok':
        try:
            with os.scandir(agents_dir) as it:
                agent_entries = sorted(it, key=lambda item: item.name)
        except OSError:
            agent_entries = []
            _record_error(errors, 'scan_io_error')
        for entry in agent_entries:
            if entry.is_symlink():
                _record_error(errors, 'symlink_detected')
                continue
            if not entry.is_dir(follow_symlinks=False):
                continue
            agent = entry.name.strip().lower()
            agent_dir = Path(entry.path)
            for filename in ('runtime.json', 'restore.json', 'hibernation.json'):
                status, payload, raw, st = _safe_read_json_mapping(agent_dir / filename)
                if status == 'missing':
                    continue
                digest_parts.append(
                    f'agent:{agent}:{filename}:{status}:{_stat_version(st) if st else None}:{hashlib.sha256(raw).hexdigest()}'
                )
                if status != 'ok' or payload is None:
                    reason = 'symlink_detected' if status == 'symlink' else 'agent_state_corrupt'
                    _record_error(errors, reason)
                    corrupt_agents.add(agent)
                    continue
                provider = str(payload.get('provider') or '').strip().lower()
                target_ids = ids_by_provider[provider] if provider and filename == 'runtime.json' else ids_global
                hib_flag = [filename == 'hibernation.json']
                _collect_nested_references(payload, paths_out=paths_global, ids_out=target_ids, hibernation_flag=hib_flag)
                for field in ('state', 'lifecycle_state', 'desired_state', 'reconcile_state'):
                    if any(tok in str(payload.get(field) or '').strip().lower() for tok in _HIBERNATION_TOKENS):
                        hib_flag[0] = True
                if hib_flag[0]:
                    hibernated_agents.add(agent)
            guard_error, guards = _retained_residency_guards(agent_dir)
            if guard_error is not None:
                _record_error(errors, guard_error)
                corrupt_agents.add(agent)
            for provider, payload in guards:
                hibernated_agents.add(agent)
                _collect_nested_references(payload, paths_out=paths_global, ids_out=ids_by_provider[provider], hibernation_flag=[True])

    snapshot_digest = hashlib.sha256('\n'.join(sorted(digest_parts)).encode('utf-8')).hexdigest()
    return ProtectedReferences(
        paths_global=frozenset(paths_global),
        ids_by_provider={k: frozenset(v) for k, v in ids_by_provider.items()},
        ids_global=frozenset(ids_global),
        bindings_by_pair=bindings_by_pair,
        corrupt_providers=frozenset(corrupt_providers),
        corrupt_agents=frozenset(corrupt_agents),
        hibernated_agents=frozenset(hibernated_agents),
        errors_by_reason=errors,
        snapshot_digest=snapshot_digest,
    )


def matches_protected_reference(
    record: TranscriptRecord,
    protected: ProtectedReferences,
    *,
    resolved_session_id: str | None = None,
) -> bool:
    candidate_abs = lexical_path(record.path)
    for ref_path in protected.paths_global:
        if candidate_abs == ref_path:
            return True
        try:
            candidate_abs.relative_to(ref_path)
            return True
        except ValueError:
            continue
    provider_ids = protected.ids_by_provider.get(record.provider, frozenset()) | protected.ids_global
    if resolved_session_id and resolved_session_id in provider_ids:
        return True
    name = record.path.name
    return any(len(session_id) >= 4 and session_id in name for session_id in provider_ids)


def inspect_agent_runtime(runtime_root: Path, agent: str, *, check_pids: bool = False) -> AgentRuntimeInfo:
    agent_dir = runtime_root / 'agents' / agent
    status_dir, _ = _validate_intermediate_dir(runtime_root, agent_dir)
    if status_dir == 'missing':
        return AgentRuntimeInfo('unmounted', False, False, False, None)
    if status_dir != 'ok':
        return AgentRuntimeInfo('unknown', True, False, True, 'symlink_detected' if status_dir == 'symlink' else 'agent_state_corrupt')

    for meta_name in ('restore.json', 'hibernation.json'):
        m_status, m_payload, _, _ = _safe_read_json_mapping(agent_dir / meta_name)
        if m_status == 'symlink':
            return AgentRuntimeInfo('unknown', True, False, True, 'symlink_detected')
        if m_status in {'corrupt', 'unreadable'}:
            return AgentRuntimeInfo('unknown', True, False, True, 'agent_state_corrupt')
        if m_status == 'ok' and (
            meta_name == 'hibernation.json'
            or (m_payload is not None and any(any(tok in str(k).lower() for tok in _HIBERNATION_TOKENS) and v for k, v in m_payload.items()))
        ):
            return AgentRuntimeInfo('mounted', True, True, False, 'hibernation_reference_active')

    guard_error, guards = _retained_residency_guards(agent_dir)
    if guard_error is not None:
        return AgentRuntimeInfo('unknown', True, False, True, guard_error)
    if guards:
        return AgentRuntimeInfo('mounted', True, True, False, 'hibernation_reference_active')

    # Validate runtime/agents/<agent>/lifecycle.json (including indirect parent symlinks!)
    lc_dir = runtime_root / 'runtime' / 'agents' / agent
    lc_dir_status, _ = _validate_intermediate_dir(runtime_root, lc_dir)
    if lc_dir_status == 'symlink':
        return AgentRuntimeInfo('unknown', True, False, True, 'symlink_detected')
    if lc_dir_status not in {'missing', 'ok'}:
        return AgentRuntimeInfo('unknown', True, False, True, 'agent_state_corrupt')
    if lc_dir_status == 'ok':
        lc_status, lc_payload, _, _ = _safe_read_json_mapping(lc_dir / 'lifecycle.json')
        if lc_status == 'symlink':
            return AgentRuntimeInfo('unknown', True, False, True, 'symlink_detected')
        if lc_status in {'corrupt', 'unreadable'}:
            return AgentRuntimeInfo('unknown', True, False, True, 'agent_state_corrupt')
        if lc_status == 'ok' and lc_payload is not None:
            lc_state = str(lc_payload.get('state') or lc_payload.get('lifecycle_state') or '').strip().lower()
            if any(tok in lc_state for tok in _HIBERNATION_TOKENS):
                return AgentRuntimeInfo('mounted', True, True, False, 'hibernation_reference_active')
            if lc_state in _ACTIVE_LIFECYCLE_STATES:
                return AgentRuntimeInfo('mounted', True, False, False, 'agent_active')
            if not lc_state or lc_state not in _STOPPED_AGENT_STATES:
                return AgentRuntimeInfo('unknown', True, False, False, 'agent_active')

    rt_status, payload, _, _ = _safe_read_json_mapping(agent_dir / 'runtime.json')
    if rt_status == 'missing':
        return AgentRuntimeInfo('unmounted', False, False, False, None)
    if rt_status == 'symlink':
        return AgentRuntimeInfo('unknown', True, False, True, 'symlink_detected')
    if rt_status != 'ok' or payload is None:
        return AgentRuntimeInfo('unknown', True, False, True, 'agent_state_corrupt')

    desired = str(payload.get('desired_state') or '').strip().lower()
    pane_state = str(payload.get('pane_state') or '').strip().lower()
    state = str(payload.get('state') or '').strip().lower()
    lifecycle_state = str(payload.get('lifecycle_state') or '').strip().lower()
    if not (state or lifecycle_state) or payload.get('agent_name', agent) != agent:
        return AgentRuntimeInfo('unknown', True, False, True, 'agent_state_corrupt')

    if any(any(tok in val for tok in _HIBERNATION_TOKENS) for val in (desired, pane_state, state, lifecycle_state)) or any(
        any(tok in str(k).lower() for tok in _HIBERNATION_TOKENS) and v for k, v in payload.items()
    ):
        return AgentRuntimeInfo('mounted', True, True, False, 'hibernation_reference_active')

    if 'queue_depth' in payload and payload.get('queue_depth') is not None:
        qd = payload.get('queue_depth')
        if isinstance(qd, bool) or not isinstance(qd, int) or qd != 0:
            return AgentRuntimeInfo('mounted', True, False, False, 'pending_jobs_exist')

    if check_pids:
        for pid_key in ('pid', 'runtime_pid'):
            raw_pid = payload.get(pid_key)
            if raw_pid is None:
                continue
            if type(raw_pid) is not int or raw_pid <= 0:
                return AgentRuntimeInfo('unknown', True, False, True, 'agent_state_corrupt')
            if is_pid_alive(raw_pid):
                return AgentRuntimeInfo('mounted', True, False, False, 'agent_active')

    if desired == 'mounted' or pane_state == 'alive' or state in _ACTIVE_AGENT_STATES or lifecycle_state in _ACTIVE_LIFECYCLE_STATES:
        return AgentRuntimeInfo('mounted', True, False, False, 'agent_active')
    if (
        desired in {'', 'stopped', 'unmounted'}
        and pane_state in _STOPPED_PANE_STATES
        and state in _STOPPED_AGENT_STATES
        and lifecycle_state in _STOPPED_AGENT_STATES
    ):
        return AgentRuntimeInfo('unmounted', False, False, False, None)
    return AgentRuntimeInfo('unknown', True, False, False, 'agent_active')


def _read_bounded_meta_line_from_fd(fd: int) -> tuple[str, bytes]:
    buf = bytearray()
    try:
        while len(buf) < MAX_CODEX_META_LINE_BYTES:
            chunk = os.read(fd, min(8192, MAX_CODEX_META_LINE_BYTES - len(buf)))
            if not chunk:
                break
            nl = chunk.find(b'\n')
            if nl != -1:
                buf.extend(chunk[:nl])
                break
            buf.extend(chunk)
        else:
            extra = os.read(fd, 1)
            if extra and extra != b'\n':
                return 'header_too_large', b''
    except OSError:
        return 'unreadable', b''
    if not buf:
        return 'empty_header', b''
    return 'ok', bytes(buf)


def _read_bounded_codex_session_meta(path: Path) -> tuple[str, dict[str, object] | None, str]:
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return 'unreadable', None, ''
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return 'not_regular', None, ''
        line_status, raw_line = _read_bounded_meta_line_from_fd(fd)
    finally:
        os.close(fd)
    if line_status != 'ok':
        return line_status, None, ''
    try:
        entry = json.loads(raw_line.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 'invalid_json', None, ''
    if not isinstance(entry, dict) or entry.get('type') != 'session_meta':
        return 'missing_session_meta', None, ''
    payload = entry.get('payload')
    if not isinstance(payload, dict):
        return 'missing_session_meta', None, ''
    return 'ok', payload, hashlib.sha256(raw_line).hexdigest()


def _extract_codex_meta_fields(payload: dict[str, object]) -> tuple[str, set[str], bool]:
    session_id = payload.get('id') or payload.get('session_id')
    if not session_id and isinstance(payload.get('session'), dict):
        session_id = payload['session'].get('id')
    if not isinstance(session_id, str) or not session_id or any(ch.isspace() or ord(ch) < 32 for ch in session_id):
        return '', set(), False

    parents: set[str] = set()
    for key in ('forked_from_id', 'parent_thread_id', 'parent_session_id', 'parent_id'):
        val = payload.get(key)
        if val is not None:
            if not isinstance(val, str) or not val.strip():
                return '', set(), False
            parents.add(val.strip())

    is_subagent = str(payload.get('thread_source') or '').strip().lower() == 'subagent'
    source = payload.get('source')
    if isinstance(source, dict) and 'subagent' in source:
        if not isinstance(source['subagent'], dict):
            return '', set(), False
        is_subagent = True
        subagent = source['subagent']
        for parent_val in (
            subagent.get('parent_thread_id'),
            subagent.get('thread_spawn', {}).get('parent_thread_id') if isinstance(subagent.get('thread_spawn'), dict) else None,
        ):
            text = str(parent_val or '').strip()
            if text:
                parents.add(text)
    if is_subagent and not parents:
        return '', set(), False
    return session_id, parents, is_subagent


def _walk_jsonl_bounded(
    parent_root: Path,
    target_dir: Path,
    *,
    file_budget_remaining: int,
    missing_ok: bool,
) -> tuple[str, list[tuple[Path, str, FileVersion]]]:
    status, root_st = _validate_intermediate_dir(parent_root, target_dir)
    if status == 'missing':
        return ('ok', []) if missing_ok else ('missing', [])
    if status != 'ok' or root_st is None:
        return ('symlink', []) if status == 'symlink' else ('error', [])

    root_dev = int(root_st.st_dev)
    seen_dirs: set[tuple[int, int]] = {(root_dev, int(root_st.st_ino))}
    stack: list[Path] = [target_dir]
    results: list[tuple[Path, str, FileVersion]] = []
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda item: item.name)
        except OSError:
            return 'error', []
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError:
                return 'error', []
            if stat.S_ISLNK(st.st_mode):
                return 'symlink', []
            if stat.S_ISDIR(st.st_mode):
                if int(st.st_dev) != root_dev:
                    return 'error', []
                key = (int(st.st_dev), int(st.st_ino))
                if key not in seen_dirs:
                    seen_dirs.add(key)
                    stack.append(Path(entry.path))
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            path = Path(entry.path)
            if path.suffix.lower() != '.jsonl':
                continue
            if len(results) + 1 > file_budget_remaining:
                return 'limit_exceeded', []
            results.append((path, path.relative_to(target_dir).as_posix(), _stat_version(st)))
    results.sort(key=lambda item: item[1])
    return 'ok', results


def analyze_codex_lineage(runtime_root: Path, agent: str, binding: ControlBindingInfo) -> CodexLineageAnalysis:
    """Bounded line-1 session_meta analysis for Codex sessions + archived-sessions/archived_sessions."""
    def _fail(reason: str) -> CodexLineageAnalysis:
        return CodexLineageAnalysis(False, reason, {}, {}, frozenset(), '')

    codex_home = runtime_root / 'agents' / agent / 'provider-state' / 'codex' / 'home'
    home_status, _ = _validate_intermediate_dir(runtime_root, codex_home)
    if home_status != 'ok':
        return _fail('symlink_detected' if home_status == 'symlink' else 'codex_lineage_unverifiable')

    s_status, session_files = _walk_jsonl_bounded(
        codex_home, codex_home / 'sessions', file_budget_remaining=MAX_CODEX_META_SCAN_FILES, missing_ok=False
    )
    if s_status != 'ok':
        return _fail('symlink_detected' if s_status == 'symlink' else 'codex_lineage_unverifiable')

    remaining_budget = MAX_CODEX_META_SCAN_FILES - len(session_files)
    archive_files: list[tuple[str, Path, str, FileVersion]] = []
    for archive_name in ('archived-sessions', 'archived_sessions'):
        a_status, a_files = _walk_jsonl_bounded(
            codex_home, codex_home / archive_name, file_budget_remaining=remaining_budget, missing_ok=True
        )
        if a_status != 'ok':
            return _fail('codex_archive_unverifiable')
        remaining_budget -= len(a_files)
        archive_files.extend((archive_name, p, rel, ver) for p, rel, ver in a_files)

    session_ids_by_path: dict[Path, str] = {}
    meta_digests_by_path: dict[Path, str] = {}
    id_to_paths: dict[str, list[Path]] = defaultdict(list)
    protected_ids: set[str] = set()
    digest_parts: list[str] = []

    for path, rel, ver in session_files:
        m_status, payload, meta_sha = _read_bounded_codex_session_meta(path)
        if m_status != 'ok' or payload is None:
            return _fail('codex_lineage_unverifiable')
        sid, parents, is_subagent = _extract_codex_meta_fields(payload)
        if not sid:
            return _fail('codex_lineage_unverifiable')
        abs_path = lexical_path(path)
        session_ids_by_path[abs_path] = sid
        meta_digests_by_path[abs_path] = meta_sha
        id_to_paths[sid].append(abs_path)
        digest_parts.append(f'sessions:{rel}:{ver}:{meta_sha}')
        if parents or is_subagent:
            protected_ids.add(sid)
            protected_ids.update(parents)

    for archive_name, path, rel, ver in archive_files:
        m_status, payload, meta_sha = _read_bounded_codex_session_meta(path)
        if m_status != 'ok' or payload is None:
            return _fail('codex_archive_unverifiable')
        sid, parents, _ = _extract_codex_meta_fields(payload)
        if not sid:
            return _fail('codex_archive_unverifiable')
        digest_parts.append(f'{archive_name}:{rel}:{ver}:{meta_sha}')
        protected_ids.add(sid)
        protected_ids.update(parents)

    if binding.session_path is None:
        return _fail('missing_session_binding')
    bound_meta_id = session_ids_by_path.get(lexical_path(binding.session_path))
    if not bound_meta_id or bound_meta_id != binding.session_id:
        return _fail('corrupt_session_binding')

    protected_paths: set[Path] = set()
    for sid, paths in id_to_paths.items():
        if len(paths) > 1 or sid in protected_ids:
            protected_paths.update(paths)

    archive_digest = hashlib.sha256('\n'.join(sorted(digest_parts)).encode('utf-8')).hexdigest()
    return CodexLineageAnalysis(True, None, session_ids_by_path, meta_digests_by_path, frozenset(protected_paths), archive_digest)


def _check_terminal_jsonl_records(
    root: Path,
    path: Path,
    *,
    id_field: str,
    status_field: str,
    terminal_values: frozenset[str],
) -> None:
    if not _require_safe_dir_or_missing(root, path.parent):
        return
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise RuntimeError('pending_jobs_exist: task ledger is unreadable') from exc
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError('symlink_detected: task ledger is a symlink')
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise RuntimeError('pending_jobs_exist: unsafe task ledger')
    latest: dict[str, str] = {}
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise RuntimeError('pending_jobs_exist: task ledger disappeared') from exc
    except OSError as exc:
        raise RuntimeError('pending_jobs_exist: task ledger is unreadable') from exc
    try:
        if _stat_version(st) != _stat_version(os.fstat(fd)):
            raise RuntimeError('pending_jobs_exist: task ledger is not a regular file')
        with os.fdopen(fd, 'r', encoding='utf-8') as handle:
            fd = -1
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                record = json.loads(text)
                if not isinstance(record, dict):
                    raise RuntimeError('pending_jobs_exist: task ledger record is malformed')
                item_id = str(record.get(id_field) or '').strip()
                if not item_id:
                    raise RuntimeError('pending_jobs_exist: task ledger record is missing id')
                latest[item_id] = str(record.get(status_field) or '').strip().lower()
    except RuntimeError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError('pending_jobs_exist: task ledger is unreadable or malformed') from exc
    finally:
        if fd >= 0:
            os.close(fd)
    # Fail closed on ANY non-terminal or unknown status
    if any(state not in terminal_values for state in latest.values()):
        raise RuntimeError('pending_jobs_exist: unresolved or unknown task/callback state exists')


def _require_no_pending_work(layout: PathLayout, runtime_root: Path, agent: str) -> None:
    # 1. Active executions directory
    if _require_safe_dir_or_missing(runtime_root, layout.ccbd_executions_dir):
        try:
            with os.scandir(layout.ccbd_executions_dir) as it:
                for entry in it:
                    if entry.is_symlink():
                        raise RuntimeError('symlink_detected: execution state file is a symlink')
                    if entry.name.endswith('.json'):
                        raise RuntimeError('pending_jobs_exist: active provider executions exist')
        except RuntimeError:
            raise
        except OSError as exc:
            raise RuntimeError('pending_jobs_exist: unable to inspect active executions') from exc

    # 2. Agent jobs.jsonl (depth-1 per agent dir) and ccbd/targets jobs.jsonl ledgers
    if _require_safe_dir_or_missing(runtime_root, layout.agents_dir):
        try:
            with os.scandir(layout.agents_dir) as it:
                agent_entries = list(it)
        except OSError as exc:
            raise RuntimeError('pending_jobs_exist: unable to inspect agent jobs directory') from exc
        for entry in agent_entries:
            if entry.is_symlink():
                raise RuntimeError('symlink_detected: agent directory is a symlink')
            if entry.is_dir(follow_symlinks=False):
                # A peer can still be mounted after the daemon has stopped. Check
                # under the same startup lock as the target before any removal.
                if entry.name != agent:
                    peer = inspect_agent_runtime(runtime_root, entry.name, check_pids=True)
                    if peer.block_reason:
                        raise RuntimeError(f'{peer.block_reason}: another agent is not safely stopped')
                _check_terminal_jsonl_records(
                    runtime_root,
                    Path(entry.path) / 'jobs.jsonl',
                    id_field='job_id',
                    status_field='status',
                    terminal_values=_TERMINAL_JOB_STATUSES,
                )

    targets_dir = layout.ccbd_dir / 'targets'
    if _require_safe_dir_or_missing(runtime_root, targets_dir):
        stack = [targets_dir]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    entries = list(it)
            except OSError as exc:
                raise RuntimeError('pending_jobs_exist: unable to inspect target jobs ledger') from exc
            for entry in entries:
                if entry.is_symlink():
                    raise RuntimeError('symlink_detected: symlink encountered in targets jobs tree')
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                elif entry.name == 'jobs.jsonl' and entry.is_file(follow_symlinks=False):
                    _check_terminal_jsonl_records(
                        runtime_root,
                        Path(entry.path),
                        id_field='job_id',
                        status_field='status',
                        terminal_values=_TERMINAL_JOB_STATUSES,
                    )

    # 3. Callbacks & active followups (strict terminal allowlists + indirect symlink checks)
    _check_terminal_jsonl_records(
        runtime_root,
        layout.ccbd_callback_edges_path,
        id_field='edge_id',
        status_field='state',
        terminal_values=_TERMINAL_CALLBACK_STATES,
    )
    _check_terminal_jsonl_records(
        runtime_root,
        layout.ccbd_active_followups_path,
        id_field='followup_id',
        status_field='status',
        terminal_values=_TERMINAL_FOLLOWUP_STATUSES,
    )

    # 4. Active mailbox delivery leases
    if _require_safe_dir_or_missing(runtime_root, layout.ccbd_leases_dir):
        try:
            with os.scandir(layout.ccbd_leases_dir) as it:
                for entry in it:
                    if entry.is_symlink():
                        raise RuntimeError('symlink_detected: lease file is a symlink')
                    if entry.name.endswith('.json'):
                        raise RuntimeError('pending_jobs_exist: active delivery lease exists')
        except RuntimeError:
            raise
        except OSError as exc:
            raise RuntimeError('pending_jobs_exist: unable to inspect delivery leases') from exc

    # 5. Reload handoff / drain
    if is_symlink_lstat(layout.ccbd_reload_handoff_path):
        raise RuntimeError('symlink_detected: reload handoff path is a symlink')
    if layout.ccbd_reload_handoff_path.exists():
        raise RuntimeError('pending_jobs_exist: reload handoff is in progress')

    drain_status, drain_payload, _, _ = _safe_read_json_mapping(layout.ccbd_reload_drain_path)
    if drain_status == 'symlink':
        raise RuntimeError('symlink_detected: reload drain path is a symlink')
    if drain_status in {'corrupt', 'unreadable'}:
        raise RuntimeError('pending_jobs_exist: reload drain state is unreadable or corrupt')
    if drain_status == 'ok' and drain_payload is not None:
        items = drain_payload.get('items', [])
        state = str(drain_payload.get('state') or '').strip().lower()
        if not isinstance(items, list) or len(items) > 0 or state not in _IDLE_DRAIN_STATES:
            raise RuntimeError('pending_jobs_exist: reload drain queue is active or unknown')


def require_stopped_and_idle_project(
    project: ResourceProject,
    runtime_root: Path,
    agent: str,
    *,
    inspect_daemon_fn: Callable | None = None,
) -> PathLayout:
    """Verify safe platform, trusted project, symlink-free ccbd, stopped daemon, no pending work, and stopped agent."""
    if not supports_safe_dir_fd_unlink():
        raise RuntimeError('platform_unsupported: safe dir_fd/O_NOFOLLOW unlink is unavailable on this platform')

    untrusted = project_untrusted_reason(project)
    if untrusted is not None:
        raise RuntimeError(f'{untrusted}: project identity is not trusted for history modification')

    layout = PathLayout(project.project_root)
    if not project.project_id or layout.project_id != project.project_id:
        raise RuntimeError('project_identity_untrusted: project identity mismatch')
    try:
        if layout.runtime_state_root.resolve() != runtime_root.resolve():
            raise RuntimeError('project_runtime_untrusted: runtime state root mismatch')
    except OSError as exc:
        raise RuntimeError('project_runtime_untrusted: unable to verify runtime state root') from exc

    # Validate ccbd dir and its metadata files BEFORE calling read-only inspect_daemon
    ccbd_exists = _require_safe_dir_or_missing(runtime_root, layout.ccbd_dir, error_code='daemon_inspection_failed')
    if ccbd_exists:
        for meta_path in (layout.ccbd_lease_path, layout.ccbd_lifecycle_path, layout.ccbd_keeper_path):
            m_status, m_payload, _, _ = _safe_read_json_mapping(meta_path)
            if m_status == 'symlink':
                raise RuntimeError('symlink_detected: daemon state file is a symlink')
            if m_status in {'corrupt', 'unreadable'}:
                raise RuntimeError('daemon_inspection_failed: daemon state file is unreadable or corrupt')
            if m_payload is None:
                continue
            if m_payload.get('project_id') != project.project_id:
                raise RuntimeError('daemon_inspection_failed: daemon state belongs to another project')
            if meta_path == layout.ccbd_lease_path and m_payload.get('mount_state') != 'unmounted':
                raise RuntimeError('daemon_running: project lease is not unmounted')
            if meta_path == layout.ccbd_keeper_path:
                raw_kpid = m_payload.get('keeper_pid')
                if type(raw_kpid) is not int or raw_kpid <= 0 or m_payload.get('state') != 'stopped':
                    raise RuntimeError('daemon_inspection_failed: keeper state is not safely stopped')
                if is_pid_alive(raw_kpid):
                    raise RuntimeError('daemon_running: ccbd keeper process is active')

    context = SimpleNamespace(
        paths=layout,
        project=SimpleNamespace(project_root=project.project_root, project_id=project.project_id),
    )
    try:
        _manager, _guard, inspection = (inspect_daemon_fn or inspect_daemon)(context)
    except Exception as exc:
        raise RuntimeError('daemon_inspection_failed: unable to verify ccbd stopped state') from exc

    if getattr(inspection, 'pid_alive', False) or getattr(inspection, 'socket_connectable', False):
        raise RuntimeError('daemon_running: project ccbd process or socket is active')
    phase = str(getattr(inspection, 'phase', '') or '').strip().lower()
    desired_state = str(getattr(inspection, 'desired_state', '') or '').strip().lower()
    if phase != 'unmounted':
        raise RuntimeError('daemon_running: project ccbd lifecycle phase is not unmounted')
    if desired_state != 'stopped':
        raise RuntimeError('daemon_running: project ccbd desired state is not stopped')

    _require_no_pending_work(layout, runtime_root, agent)

    runtime_info = inspect_agent_runtime(runtime_root, agent, check_pids=True)
    if runtime_info.block_reason is not None:
        raise RuntimeError(f'{runtime_info.block_reason}: target agent is not safely stopped')

    return layout


def _open_parent_dir_fd_nofollow(root: Path, target: Path) -> tuple[int | None, str | None]:
    root_abs = lexical_path(root)
    target_abs = lexical_path(target)
    try:
        rel = target_abs.relative_to(root_abs)
    except ValueError:
        return None, None
    if not rel.parts:
        return None, None
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        current_fd = os.open(root_abs.anchor, dir_flags)
    except OSError:
        return None, None
    for part in (*root_abs.parts[1:], *rel.parts[:-1]):
        try:
            next_fd = os.open(part, dir_flags, dir_fd=current_fd)
        except OSError:
            os.close(current_fd)
            return None, None
        os.close(current_fd)
        current_fd = next_fd
    return current_fd, rel.parts[-1]


def safe_unlink_verified(
    root: Path,
    path: Path,
    expected_version: FileVersion,
    expected_meta_sha256: str,
) -> tuple[bool, str | None]:
    """Verify version plus Codex metadata or a complete native file before unlinking."""
    if not supports_safe_dir_fd_unlink():
        return False, 'platform_unsupported'
    if expected_version.nlink != 1:
        return False, 'hardlink_not_allowed'
    if not check_no_symlink_between(root, path):
        return False, 'symlink_detected'

    parent_fd, name = _open_parent_dir_fd_nofollow(root, path)
    if parent_fd is None or name is None:
        return False, 'symlink_detected'
    try:
        try:
            file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
        except FileNotFoundError:
            return False, 'candidate_modified_or_missing'
        except OSError:
            return False, 'symlink_detected'
        try:
            fst = os.fstat(file_fd)
            if not stat.S_ISREG(fst.st_mode):
                return False, 'candidate_modified_or_missing'
            if int(fst.st_nlink) != 1:
                return False, 'hardlink_not_allowed'
            if _stat_version(fst) != expected_version:
                return False, 'candidate_modified_or_missing'
            if expected_meta_sha256.startswith('file:'):
                digest = hashlib.sha256()
                remaining = expected_version.size
                try:
                    while remaining:
                        chunk = os.read(file_fd, min(65536, remaining))
                        if not chunk:
                            return False, 'candidate_modified_or_missing'
                        digest.update(chunk)
                        remaining -= len(chunk)
                except OSError:
                    return False, 'candidate_modified_or_missing'
                if 'file:' + digest.hexdigest() != expected_meta_sha256:
                    return False, 'candidate_modified_or_missing'
            else:
                line_status, raw_line = _read_bounded_meta_line_from_fd(file_fd)
                if line_status != 'ok' or hashlib.sha256(raw_line).hexdigest() != expected_meta_sha256:
                    return False, 'candidate_modified_or_missing'
        finally:
            os.close(file_fd)
        try:
            pre_st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError:
            return False, 'candidate_modified_or_missing'
        if stat.S_ISLNK(pre_st.st_mode):
            return False, 'symlink_detected'
        if not stat.S_ISREG(pre_st.st_mode) or int(pre_st.st_nlink) != 1 or _stat_version(pre_st) != expected_version:
            return False, 'candidate_modified_or_missing'
        try:
            os.unlink(name, dir_fd=parent_fd)
        except OSError:
            return False, 'delete_failed'
        return True, None
    finally:
        os.close(parent_fd)


__all__ = [
    'ALLOWED_HISTORY_RETENTION_DAYS',
    'ALL_MANAGED_PROVIDERS',
    'AgentRuntimeInfo',
    'CodexLineageAnalysis',
    'ControlBindingInfo',
    'DEFAULT_HISTORY_RETENTION_DAYS',
    'FileVersion',
    'HISTORY_WINDOW_DAYS',
    'MAX_CODEX_META_LINE_BYTES',
    'MAX_CODEX_META_SCAN_FILES',
    'MAX_SCAN_ENTRIES_PER_PROVIDER',
    'ProtectedReferences',
    'TranscriptRecord',
    'analyze_codex_lineage',
    'check_no_symlink_between',
    'collect_protected_references',
    'dir_identity',
    'discover_known_agents',
    'effective_runtime_root',
    'inspect_agent_runtime',
    'is_symlink_lstat',
    'lexical_path',
    'matches_protected_reference',
    'normalize_agent_name_strict',
    'project_untrusted_reason',
    'require_stopped_and_idle_project',
    'safe_unlink_verified',
    'scan_managed_transcripts',
    'supports_safe_dir_fd_unlink',
    'validate_retention_days',
]
