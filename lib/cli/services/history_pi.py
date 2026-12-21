"""Native Pi and OMP session journals for managed history cleanup.

Both CLIs append one JSON object per line: a ``{"type": "session"}`` header
(OMP precedes it with one fixed ``title`` slot) followed by tree entries. A
journal is deletable only when it lies directly in a managed session root (or
in one of that root's cwd buckets), its header ``cwd`` belongs to the project,
it holds a user or assistant message, and no fork lineage names it.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re

from .agent_history_guards import _provider_transcript_roots
from .history_native import NativeContext, NativeSession, timestamp_ns

_SESSION_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_TEXT_TYPES = frozenset({'text', 'input_text', 'output_text'})
_ROLES = frozenset({'user', 'assistant'})
_TITLE_SOURCES = frozenset({'auto', 'user'})
_LINEAGE_KEYS = ('parentSession', 'branchOf', 'continuationOf')
_WORK_DIR_KEYS = ('work_dir', 'work_dir_norm', 'workspace_path')
_CURRENT_VERSION = 3


def parse(ctx: NativeContext) -> NativeSession:
    provider = ctx.item.provider
    if provider not in ('pi', 'omp'):
        raise ValueError(f'pi_unsupported_provider:{provider}')
    path = Path(ctx.item.path)
    for root, _kind in _provider_transcript_roots(ctx.state_dir, provider):
        try:
            tail = path.relative_to(root).parts
        except ValueError:
            continue
        break
    else:
        raise ValueError('pi_transcript_path_shape')
    # A journal sits directly in a session root or in one of its cwd buckets
    # (``-<encoded cwd>``). Deeper files are subagent/advisor transcripts kept
    # inside a parent journal's artifacts directory.
    if len(tail) > 2 or (len(tail) == 2 and not tail[0].startswith('-')):
        return _sidechain(path, tail)
    return _journal(ctx, provider)


def _sidechain(path: Path, tail: tuple[str, ...]) -> NativeSession:
    root = path.parents[len(tail) - 1]
    parents = tuple(
        f'{root.joinpath(*tail[:index])}.jsonl'
        for index in range(1, len(tail))
        if not tail[index - 1].startswith('-')
    )
    digest = hashlib.sha256('/'.join(tail).encode('utf-8', 'surrogateescape')).hexdigest()[:32]
    return NativeSession(f'sidechain-{digest}', None, parents, True)


def _journal(ctx: NativeContext, provider: str) -> NativeSession:
    header: dict[str, object] | None = None
    session_id = ''
    parents: tuple[str, ...] = ()
    activity: int | None = None
    message_ns: int | None = None
    usable = subagent = False
    for index, row in enumerate(ctx.rows()):
        kind = row.get('type')
        if not isinstance(kind, str) or not kind:
            raise ValueError('pi_entry_type_invalid')
        if header is None:
            if index == 0 and provider == 'omp' and kind == 'title':
                if (
                    type(row.get('v')) is not int or row['v'] != 1
                    or any(not isinstance(row.get(key), str) for key in ('title', 'updatedAt', 'pad'))
                    or row.get('source', 'auto') not in _TITLE_SOURCES
                ):
                    raise ValueError('omp_title_slot_invalid')
                activity = _later(activity, timestamp_ns(row['updatedAt']))
                continue
            if kind != 'session':
                raise ValueError('pi_session_header_missing')
            header = row
            session_id = _require_session_id(row.get('id'))
            name = ctx.item.path.name
            if name != f'{session_id}.jsonl' and not name.endswith(f'_{session_id}.jsonl'):
                raise ValueError('pi_session_filename_mismatch')
            version = row.get('version', 1)
            if type(version) is not int or not 1 <= version <= _CURRENT_VERSION:
                raise ValueError('pi_session_version_unsupported')
            _require_member(ctx, row)
            parents = _lineage(row)
        elif kind in ('session', 'title'):
            raise ValueError('pi_session_header_misplaced')
        if row.get('timestamp') is not None:
            activity = _later(activity, timestamp_ns(row['timestamp']))
        if kind == 'message':
            message = row.get('message')
            if isinstance(message, dict) and message.get('role') in _ROLES and _has_content(message.get('content')):
                usable = True
                for stamp in (row.get('timestamp'), message.get('timestamp')):
                    if stamp is not None:
                        message_ns = _later(message_ns, timestamp_ns(stamp))
                        activity = _later(activity, message_ns)
        elif kind == 'session_init':
            subagent = True
    if header is None:
        raise ValueError('pi_session_header_missing')
    if not usable:
        return NativeSession(session_id, None, parents, True)
    # Entries of a v1 journal carry no timestamps; the file's own mtime is then
    # the only activity evidence.
    return NativeSession(
        session_id, activity if activity is not None else ctx.item.version.mtime_ns, parents, bool(parents) or subagent,
        message_ns=message_ns,
    )


def _later(current: int | None, value: int) -> int:
    return value if current is None else max(current, value)


def _has_content(content: object) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list):
        return False
    for part in content:
        if isinstance(part, str) and part.strip():
            return True
        if not isinstance(part, dict):
            continue
        text = part.get('text')
        if isinstance(text, str) and text.strip():
            return True
        kind = part.get('type')
        if isinstance(kind, str) and kind.strip() and kind.strip().lower() not in _TEXT_TYPES:
            return True
    return False


def _require_session_id(value: object) -> str:
    if not isinstance(value, str) or not _SESSION_ID_RE.fullmatch(value):
        raise ValueError('pi_session_id_invalid')
    return value


def _absolute(value: object) -> Path:
    path = Path(str(value))
    if not path.is_absolute():
        raise ValueError('pi_path_not_absolute')
    return path.resolve(strict=False)


def _require_member(ctx: NativeContext, header: dict[str, object]) -> None:
    cwd = header.get('cwd')
    if not isinstance(cwd, str) or not cwd.strip():
        raise ValueError('pi_session_cwd_missing')
    target = _absolute(cwd)
    # Sessions ran in the project tree, in the launch work dir, or in an OMP
    # worktree created inside this agent's own provider state.
    roots = [ctx.project_root, ctx.state_dir, *(ctx.binding.get(key) for key in _WORK_DIR_KEYS)]
    for root in roots:
        if isinstance(root, (str, Path)) and str(root).strip():
            resolved = _absolute(root)
            if resolved == target or resolved in target.parents:
                return
    raise ValueError('pi_foreign_project')


def _lineage(header: dict[str, object]) -> tuple[str, ...]:
    parents = [_reference(header[key]) for key in _LINEAGE_KEYS if header.get(key) is not None]
    moved = header.get('previousSessionFiles')
    if moved is not None:
        if not isinstance(moved, list):
            raise ValueError('pi_lineage_invalid')
        parents.extend(_reference(value) for value in moved)
    return tuple(dict.fromkeys(parents))


def _reference(value: object) -> str:
    # ``parentSession`` carries the parent's id (fork, continuation, task) or,
    # for rewind/edit/retry branches and upstream Pi forks, the parent's path.
    if isinstance(value, str) and _SESSION_ID_RE.fullmatch(value) and not value.endswith('.jsonl'):
        return value
    if isinstance(value, str) and os.path.isabs(value):
        return os.path.normpath(value)
    raise ValueError('pi_lineage_invalid')


__all__ = ['parse']
