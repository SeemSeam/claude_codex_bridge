"""Droid (Factory CLI) and DeepSeek (Deep Code) transcript parsing for history cleanup.

Droid keeps ``<session-id>.jsonl`` directly below a managed ``home/sessions`` or
``home/.factory/sessions`` root, or one cwd-keyed directory deeper. The first
record is ``session_start`` naming the session (``id``) and the directory it ran
in (``cwd``). ``message`` records carry an RFC 3339 ``timestamp`` and a nested
``message`` with Anthropic-style ``role``/``content``. A fork (``parent``) or a
subagent transcript (``callingSessionId``) is never deleted and keeps its origin.
The sibling ``<session-id>.settings.json`` is a token/model snapshot that bears
on neither identity nor lineage, so it is deliberately not read as evidence.

DeepSeek keeps ``<session-id>.jsonl`` message logs below
``home/.deepcode/projects/<project-code>/``, where ``<project-code>`` derives
from the working directory, plus ``sessions-index.json``: Deep Code's own resume
list with ``originalPath`` and ``forkedFrom`` lineage. A transcript still listed
there is never deleted, because the index would keep a dangling entry that CCB
cannot rewrite; only message logs Deep Code already dropped from its index are
removable.

Anything a parser cannot prove raises ``ValueError``.
"""
from __future__ import annotations

from pathlib import Path
import re

from provider_backends.deepseek.native_log import deepseek_project_code

from .history_native import NativeContext, NativeSession, timestamp_ns

_SESSION_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')

_DROID_ROOTS = (('home', 'sessions'), ('home', '.factory', 'sessions'))
_DROID_LINEAGE = ('parent', 'callingSessionId')

_DEEPSEEK_PROJECTS = ('home', '.deepcode', 'projects')
_DEEPSEEK_ROLES = frozenset({'system', 'user', 'assistant', 'tool'})
_CONVERSATION_ROLES = frozenset({'user', 'assistant'})
_DEEPSEEK_TIMES = ('createTime', 'updateTime', 'timestamp')
_SESSION_INDEX = 'sessions-index.json'


# --- Droid -------------------------------------------------------------------

def _parse_droid(ctx: NativeContext) -> NativeSession:
    path = Path(ctx.item.path)
    tail = _tail(path, ctx.state_dir, _DROID_ROOTS)
    if path.suffix != '.jsonl' or len(tail) not in (1, 2):
        raise ValueError('droid_transcript_path_shape')
    session_id = _session_id(path.stem, 'droid_session_id')
    rows = ctx.rows()
    start = next(rows, None)
    if start is None or start.get('type') != 'session_start':
        raise ValueError('droid_session_start_missing')
    if start.get('id') not in (None, '', session_id):
        raise ValueError('droid_session_identity')
    cwd = start.get('cwd')
    if not isinstance(cwd, str) or not cwd.strip() or not Path(cwd).is_absolute():
        raise ValueError('droid_cwd_invalid')
    if not _within(cwd, _project_dirs(ctx)):
        raise ValueError('droid_foreign_project')
    parents = tuple(
        dict.fromkeys(parent for parent in (_reference(start.get(key)) for key in _DROID_LINEAGE) if parent)
    )
    _require_bound(ctx, 'droid', path, session_id)

    usable = False
    latest: int | None = None
    message_ns: int | None = None
    for row in rows:
        kind = row.get('type')
        if not isinstance(kind, str) or not kind:
            raise ValueError('droid_record_type')
        if kind == 'session_start':
            raise ValueError('droid_session_start_duplicate')
        latest = _later(latest, row.get('timestamp'))
        if kind == 'message':
            role = _message_role(row)
            content = row['message'].get('content')
        elif kind in _CONVERSATION_ROLES:
            role = kind
            content = row.get('content')
        else:
            continue
        if role in _CONVERSATION_ROLES and _has_text(content):
            message_ns = _later(message_ns, row.get('timestamp'))
            if role == 'user':
                usable = True
    if parents:
        return NativeSession(session_id, latest, parents, True, message_ns) if usable else NativeSession(
            session_id, protected=True, parents=parents
        )
    if not usable:
        return NativeSession(session_id, protected=True)
    return NativeSession(session_id, activity_ns=latest, message_ns=message_ns)


def _message_role(row: dict[str, object]) -> str:
    message = row.get('message')
    role = message.get('role') if isinstance(message, dict) else None
    if not isinstance(role, str) or not role:
        raise ValueError('droid_message_shape')
    return role


def _has_text(content: object) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list):
        raise ValueError('droid_message_shape')
    return any(
        isinstance(part, dict) and part.get('type') != 'thinking'
        and isinstance(part.get('text'), str) and part['text'].strip()
        for part in content
    )


# --- DeepSeek ----------------------------------------------------------------

def _parse_deepseek(ctx: NativeContext) -> NativeSession:
    path = Path(ctx.item.path)
    tail = _tail(path, ctx.state_dir, (_DEEPSEEK_PROJECTS,))
    if path.suffix != '.jsonl' or len(tail) != 2:
        raise ValueError('deepseek_transcript_path_shape')
    session_id = _session_id(path.stem, 'deepseek_session_id')
    dirs = _project_dirs(ctx)
    if tail[0] not in {deepseek_project_code(root) for root in dirs}:
        raise ValueError('deepseek_project_mismatch')
    _require_bound(ctx, 'deepseek', path, session_id)

    usable = False
    latest: int | None = None
    message_ns: int | None = None
    for row in ctx.rows():
        role = row.get('role')
        if not isinstance(role, str) or role not in _DEEPSEEK_ROLES:
            raise ValueError('deepseek_message_role')
        if row.get('sessionId') not in (None, session_id):
            raise ValueError('deepseek_session_mismatch')
        if role == 'user' and _is_prompt(row):
            usable = True
        latest = _later(latest, *(row.get(key) for key in _DEEPSEEK_TIMES))
        if role in _CONVERSATION_ROLES:
            message_ns = _later(message_ns, *(row.get(key) for key in _DEEPSEEK_TIMES))
    if not usable:
        return NativeSession(session_id, protected=True)

    index = ctx.sidecar(path.parent / _SESSION_INDEX)
    if index is None:
        return NativeSession(session_id, activity_ns=latest, message_ns=message_ns)
    groups = [index[key] for key in ('entries', 'sessions', 'items', 'data') if key in index]
    if len(groups) != 1 or not isinstance(groups[0], list):
        raise ValueError('deepseek_index_shape')
    if index.get('originalPath') is not None and not _within(index['originalPath'], dirs):
        raise ValueError('deepseek_project_mismatch')
    entry = None
    parents: tuple[str, ...] = ()
    referenced = False
    for item in groups[0]:
        if not isinstance(item, dict):
            raise ValueError('deepseek_index_shape')
        ids = {_session_id(item[key], 'deepseek_index_identity') for key in ('id', 'sessionId', 'session_id') if key in item}
        if len(ids) != 1:
            raise ValueError('deepseek_index_identity')
        fork = item.get('forkedFrom')
        parent = None
        if fork is not None:
            if not isinstance(fork, dict):
                raise ValueError('deepseek_fork_lineage')
            parent = _session_id(fork.get('sessionId'), 'deepseek_fork_lineage')
            # The child transcript may already be missing from disk.
            referenced |= parent == session_id
        if session_id in ids:
            if entry is not None:
                raise ValueError('deepseek_index_identity')
            entry = item
            if parent:
                parents = (parent,)
    if entry is None:
        return NativeSession(session_id, activity_ns=latest, protected=referenced, message_ns=message_ns)
    # A rename or status change touches only the index entry, never a message.
    latest = _later(latest, *(entry.get(key) for key in _DEEPSEEK_TIMES))
    return NativeSession(session_id, latest, parents, True, message_ns)


def _is_prompt(row: dict[str, object]) -> bool:
    content = row.get('content')
    if content is None:
        params = row.get('contentParams')
        return isinstance(params, list) and bool(params)
    if not isinstance(content, str):
        raise ValueError('deepseek_message_shape')
    return bool(content.strip())


# --- Shared ------------------------------------------------------------------

def parse(ctx: NativeContext) -> NativeSession:
    """Classify one ``.jsonl`` transcript below the managed provider state."""
    parser = _PARSERS.get(ctx.item.provider)
    if parser is None:
        raise ValueError(f'native_unsupported_provider:{ctx.item.provider}')
    return parser(ctx)


def _tail(path: Path, state_dir: Path, roots: tuple[tuple[str, ...], ...]) -> tuple[str, ...]:
    try:
        rel = path.relative_to(state_dir).parts
    except ValueError:
        return ()
    for root in roots:
        if rel[:len(root)] == root:
            return rel[len(root):]
    return ()


def _session_id(value: object, reason: str) -> str:
    if not isinstance(value, str) or not _SESSION_ID_RE.fullmatch(value):
        raise ValueError(reason)
    return value


def _reference(value: object) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return ''
    return _session_id(value, 'droid_lineage')


def _project_dirs(ctx: NativeContext) -> tuple[Path, ...]:
    """Resolved directories the agent's native process may legitimately have run in."""
    root = Path(ctx.project_root).resolve()
    work = ctx.binding.get('work_dir')
    if not work:
        return (root,)
    if not isinstance(work, str) or not Path(work).is_absolute() or '..' in Path(work).parts:
        raise ValueError('invalid working directory')
    workspace = Path(work).resolve()
    if not workspace.is_relative_to(root) and not (
            ctx.binding.get('project_root') == str(root) and ctx.binding.get('workspace_path') == work):
        raise ValueError('unverified working directory')
    return (root,) if workspace == root else (root, workspace)


def _within(value: object, dirs: tuple[Path, ...]) -> bool:
    if not isinstance(value, str) or not value.strip() or not Path(value).is_absolute():
        return False
    target = Path(value).expanduser().resolve(strict=False)
    return any(target == root or target.is_relative_to(root) for root in dirs)


def _require_bound(ctx: NativeContext, provider: str, path: Path, session_id: str) -> None:
    bound = ctx.binding.get(f'{provider}_session_path')
    if (
        isinstance(bound, str) and bound
        and Path(bound).expanduser().resolve(strict=False) == path.resolve(strict=False)
        and ctx.binding.get(f'{provider}_session_id') != session_id
    ):
        raise ValueError(f'{provider}_bound_session_mismatch')


def _later(latest: int | None, *values: object) -> int | None:
    for value in values:
        if value is not None:
            stamp = timestamp_ns(value)
            latest = stamp if latest is None else max(latest, stamp)
    return latest


_PARSERS = {'droid': _parse_droid, 'deepseek': _parse_deepseek}


__all__ = ['parse']
