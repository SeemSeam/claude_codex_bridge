"""Gemini native chat transcript parsing for managed history cleanup."""
from __future__ import annotations

import re
from pathlib import Path

from provider_backends.gemini.comm_runtime.project_hash_runtime.candidates import (
    candidate_bases,
    matches_project_name,
    suffix_pattern,
)
from provider_backends.gemini.comm_runtime.project_hash_runtime.normalization import (
    normalize_project_path,
)

from .history_native import NativeContext, NativeSession, timestamp_ns

_SESSION_NAME_RE = re.compile(r'^session-[^/\\]+\.json$')
_CONVERSATION_TYPES = frozenset({'user', 'gemini'})


def parse(ctx: NativeContext) -> NativeSession:
    path = ctx.item.path
    chats_root = ctx.state_dir / 'home' / '.gemini' / 'tmp'
    try:
        rel = path.relative_to(chats_root).parts
    except ValueError:
        rel = ()
    if len(rel) != 3 or rel[1] != 'chats' or not _SESSION_NAME_RE.fullmatch(rel[2]):
        # logs, markers, nested or foreign-layout files are never conversation history
        return NativeSession(session_id=path.name, protected=True)

    _require_project_membership(ctx, chats_root / rel[0])

    document = ctx.document()
    if not isinstance(document, dict):
        raise ValueError('gemini_chat_shape')
    session_id = document.get('sessionId')
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError('gemini_chat_session_id')
    messages = document.get('messages')
    if not isinstance(messages, list):
        raise ValueError('gemini_chat_messages')
    activity: int | None = None
    message_ns: int | None = None
    usable = False
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError('gemini_chat_message_shape')
        is_chat = message.get('type') in _CONVERSATION_TYPES and _has_content(message.get('content'))
        usable |= is_chat
        if message.get('timestamp') is not None:
            stamp = timestamp_ns(message['timestamp'])
            activity = _latest(activity, stamp)
            if is_chat:
                message_ns = _latest(message_ns, stamp)
    for key in ('startTime', 'lastUpdated'):
        if document.get(key) is not None:
            activity = _latest(activity, timestamp_ns(document[key]))
    if not usable and messages:
        raise ValueError('gemini_chat_no_conversation')
    return NativeSession(session_id=session_id.strip(), activity_ns=activity if usable else None,
                         protected=not usable, message_ns=message_ns)


def _latest(current: int | None, value: int) -> int:
    return value if current is None else max(current, value)


def _has_content(content: object) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(isinstance(part, dict) and isinstance(part.get('text'), str) and part['text'].strip() for part in content)
    return False


def _require_project_membership(ctx: NativeContext, project_dir: Path) -> None:
    root = Path(ctx.project_root)
    marker = ctx.marker(project_dir / '.project_root')
    if marker is not None:
        if not marker or normalize_project_path(marker) != normalize_project_path(root):
            raise ValueError('gemini_chat_foreign_project')
        return
    raw_base, slug_base, sha256 = candidate_bases(root)
    if project_dir.name != sha256 and not matches_project_name(
        project_dir.name, raw_base=raw_base, slug_base=slug_base, suffix_re=suffix_pattern(slug_base)
    ):
        raise ValueError('gemini_chat_foreign_project')
