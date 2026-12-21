"""Claude Code native transcript parsing for managed history cleanup.

Claude Code keeps everything below ``home/.claude/projects``: one directory per
working directory (its name is the path with every non-alphanumeric character
replaced by ``-``) holding ``<session-id>.jsonl`` transcripts, an optional
``sessions-index.json`` that the native resume picker reads, and subagent
sidechains below ``<session-id>/subagents/`` (legacy: ``subagents/``).
Sidechains and indexed transcripts are never deleted, and a subagent transcript
also protects the session that spawned it. Everything else must be a real
conversation whose ``cwd`` lies inside the CCB project.
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Iterator

from provider_backends.claude.registry_support.pathing_runtime.normalization import (
    normalize_project_path,
    path_within,
)
from provider_backends.claude.resolver_runtime.pathing import project_key_for_path

from .history_native import NativeContext, NativeSession, timestamp_ns

_PROJECTS_ROOT = ('home', '.claude', 'projects')
_SESSION_INDEX = 'sessions-index.json'
_SESSION_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_CONVERSATION_TYPES = frozenset({'user', 'assistant'})


def parse(ctx: NativeContext) -> NativeSession:
    """Classify one ``.jsonl`` file below the managed ``home/.claude/projects`` root."""
    path = Path(ctx.item.path)
    try:
        rel = path.relative_to(ctx.state_dir.joinpath(*_PROJECTS_ROOT)).parts
    except ValueError:
        rel = ()
    if path.suffix != '.jsonl' or not 2 <= len(rel) <= 4:
        return NativeSession(path.stem, protected=True)
    if len(rel) > 2:
        return _sidechain(ctx, path, rel)
    conversation = _Conversation(ctx)
    if conversation.parent:
        # A subagent transcript stored beside its parent session.
        return NativeSession(path.stem, parents=(conversation.parent,), protected=True)
    if not conversation.usable:
        return NativeSession(path.stem, protected=True)
    session_id = _session_id(path.stem)
    _require_project(ctx, rel[0], conversation)
    activity = ctx.item.version.mtime_ns if conversation.latest_ns is None else conversation.latest_ns
    return NativeSession(session_id, activity_ns=activity, protected=_indexed(ctx, path, session_id),
                         message_ns=conversation.latest_ns)


class _Conversation:
    """Evidence gathered from the ``user``/``assistant`` rows of one transcript."""

    def __init__(self, ctx: NativeContext) -> None:
        self.usable = False
        self.parent = ''
        self.cwds: set[str] = set()
        self.latest_ns: int | None = None
        for row in ctx.rows():
            entry_type = row.get('type')
            if not isinstance(entry_type, str) or entry_type not in _CONVERSATION_TYPES:
                continue
            if row.get('isSidechain') is True:
                self.parent = _session_id(row.get('sessionId'))
                if not self.parent:
                    raise ValueError('claude_session_id')
                break
            if not _has_content(entry_type, row.get('message')):
                continue
            if _session_id(row.get('sessionId')) != ctx.item.path.stem:
                raise ValueError('claude_session_id')
            self.usable = True
            cwd = row.get('cwd')
            if cwd is not None:
                if not isinstance(cwd, str) or not Path(cwd.strip()).is_absolute():
                    raise ValueError('claude_project_path')
                self.cwds.add(cwd.strip())
            if row.get('timestamp') is not None:
                stamp = timestamp_ns(row['timestamp'])
                self.latest_ns = stamp if self.latest_ns is None else max(self.latest_ns, stamp)


def _has_content(entry_type: str, message: object) -> bool:
    if not isinstance(message, dict) or str(message.get('role') or entry_type).strip().lower() != entry_type:
        return False
    content = message.get('content')
    if isinstance(content, str):
        return bool(content.strip())
    return isinstance(content, list) and any(
        isinstance(part, dict) and isinstance(part.get('type'), str) and part['type'].strip() for part in content
    )


def _session_id(value: object) -> str:
    if value is None:
        return ''
    if not isinstance(value, str) or not _SESSION_ID_RE.fullmatch(value.strip()):
        raise ValueError('claude_session_id')
    return value.strip()


def _require_project(ctx: NativeContext, key: str, conversation: _Conversation) -> None:
    root = Path(ctx.project_root)
    if conversation.cwds:
        if not all(path_within(cwd, root) for cwd in conversation.cwds):
            raise ValueError('claude_foreign_project')
    elif key not in {project_key_for_path(root), project_key_for_path(root.resolve())}:
        # Without a recorded cwd only the project directory name vouches for membership.
        raise ValueError('claude_project_unverified')


def _indexed(ctx: NativeContext, path: Path, session_id: str) -> bool:
    """True while Claude Code's own ``sessions-index.json`` still lists this transcript."""
    index = ctx.sidecar(path.parent / _SESSION_INDEX)
    if index is None:
        return False
    resolved: str | None = None
    for entry in _index_entries(index):
        if entry.get('sessionId') == session_id:
            return True
        full_path = entry.get('fullPath')
        if not isinstance(full_path, str) or Path(full_path).name != path.name:
            continue
        if resolved is None:
            resolved = normalize_project_path(path)
        if normalize_project_path(path.parent / full_path) == resolved:
            return True
    return False


def _index_entries(index: dict[str, object]) -> Iterator[dict[str, object]]:
    """Both index shapes the repo reads: ``entries`` (Claude Code) and ``sessions`` (legacy reader)."""
    for key in ('entries', 'sessions'):
        entries = index.get(key)
        if entries is None:
            continue
        if not isinstance(entries, list):
            raise ValueError('claude_index_shape')
        for entry in entries:
            if not isinstance(entry, dict) or not (entry.get('sessionId') or entry.get('fullPath')):
                raise ValueError('claude_index_shape')
            yield entry


def _sidechain(ctx: NativeContext, path: Path, rel: tuple[str, ...]) -> NativeSession:
    """A subagent transcript is never deleted and protects the session that spawned it."""
    if len(rel) == 4 and rel[2] == 'subagents' and rel[1] != 'subagents':
        parent = str(path.parents[2] / f'{rel[1]}.jsonl')
    elif len(rel) == 3 and rel[1] == 'subagents':
        parent = _legacy_parent(ctx)
    else:
        parent = ''
    return NativeSession(path.stem, parents=(parent,) if parent else (), protected=True)


def _legacy_parent(ctx: NativeContext) -> str:
    for row in ctx.rows():
        session_id = _session_id(row.get('sessionId'))
        if session_id:
            return session_id
    return ''


__all__ = ['parse']
