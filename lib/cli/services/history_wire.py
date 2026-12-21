"""Kimi, Grok and Agy native transcript parsing for history cleanup.

Kimi keeps one ``wire.jsonl`` per native session below a project-keyed
directory: ``home/.kimi/sessions/<md5 of the working directory>/<session>/`` or
``home/.kimi-code/sessions/<wd_name_sha256>/<session>/agents/<agent>/``. Those
directory names are the only session identity and project evidence. Rows are
either ``{timestamp, message: {type, payload}}`` or flat ``{type, payload
fields, time}`` turn events; a prompt arrives as ``TurnBegin``/``turn.prompt``/
``turn.started`` or a ``context.append_message`` whose role is ``user``.

Grok appends ACP ``session/update`` notifications to
``home/.grok/sessions/**/updates.jsonl``. ``params.sessionId`` is the only
identity; the events carry no evidenced timestamp.

Agy writes ``home/.gemini/antigravity-cli/brain/<conversation>/.system_generated/logs/transcript*.jsonl``
(or ``.antigravity/brain/...``) with ``source``/``type``/``created_at`` rows.
``brain/<conversation>`` is the identity. Transcript-named files anywhere else
are not conversation history and are kept without being read.

Nothing here proves intra-provider references: one native session spread over
several files shares one identity and is therefore kept as a whole. Anything a
parser cannot prove raises ``ValueError``.
"""
from __future__ import annotations

from pathlib import Path
import re

from .history_droid import _later, _project_dirs, _require_bound, _session_id, _tail
from .history_native import NativeContext, NativeSession

_KIMI_ROOTS = (
    ('home', '.kimi', 'sessions'), ('home', '.kimi-code', 'sessions'),
    ('home', '.kimi', 'share', 'sessions'), ('home', 'sessions'),
)
_KIMI_PROMPTS = frozenset({'TurnBegin', 'turn.prompt', 'turn.started'})
_KIMI_TURNS = frozenset({
    'context.append_message', 'ContentPart', 'assistant.delta', 'context.append_loop_event', 'TurnEnd', 'turn.ended',
})
_TEXT_KEYS = ('text', 'content', 'input', 'user_input', 'message')
_GROK_ROOTS = (('home', '.grok', 'sessions'),)
_GROK_UPDATE = re.compile(r'(?:^|[/.])session/update$')
_GROK_MESSAGES = frozenset({'user_message_chunk', 'agent_message_chunk'})
_TIMES = ('timestamp', 'time', 'created_at', 'completed_at', 'updated_at')
_AGY_ROOTS = (('home', '.gemini', 'antigravity-cli', 'brain'), ('home', '.antigravity', 'brain'))
_AGY_LOGS = ('.system_generated', 'logs')


def parse(ctx: NativeContext) -> NativeSession:
    """Classify one transcript of a wire-protocol provider below the managed provider state."""
    parser = _PARSERS.get(ctx.item.provider)
    if parser is None:
        raise ValueError(f'native_unsupported_provider:{ctx.item.provider}')
    return parser(ctx)


# --- Kimi ---------------------------------------------------------------------

def _parse_kimi(ctx: NativeContext) -> NativeSession:
    from provider_backends.kimi.native_log import kimi_code_project_dirname, kimi_project_hash

    path = Path(ctx.item.path)
    tail = _tail(path, ctx.state_dir, _KIMI_ROOTS)
    if tail[-1:] != ('wire.jsonl',) or len(tail) not in (3, 5) or (len(tail) == 5 and tail[2] != 'agents'):
        raise ValueError('kimi_transcript_path_shape')
    session_id = _session_id(tail[1], 'kimi_session_id')
    if len(tail) == 5:
        _session_id(tail[3], 'kimi_agent_id')
        project_key = kimi_code_project_dirname
    else:
        project_key = kimi_project_hash
    if tail[0] not in {project_key(directory) for directory in _project_dirs(ctx)}:
        raise ValueError('kimi_project_mismatch')
    _require_bound(ctx, 'kimi', path, session_id)

    usable = False
    activity: int | None = None
    message_ns: int | None = None
    for row in ctx.rows():
        event = row.get('message')
        nested = isinstance(event, dict) and isinstance(event.get('type'), str)
        kind = event.get('type') if nested else row.get('type')
        if not isinstance(kind, str) or not kind:
            raise ValueError('kimi_event_type')
        if nested:
            payload = event.get('payload') if isinstance(event.get('payload'), dict) else {}
        else:
            payload = row
        stamp = _stamp(row, ('timestamp', 'time'))
        activity = _later(activity, stamp)
        if kind in _KIMI_PROMPTS:
            usable |= any(_text(payload.get(key)).strip() for key in _TEXT_KEYS)
        elif kind == 'context.append_message':
            message = payload.get('message')
            if isinstance(message, dict):
                role = message.get('role')
                usable |= (
                    isinstance(role, str) and role.strip().lower() == 'user'
                    and bool(_text(message.get('content')).strip())
                )
        if kind in _KIMI_PROMPTS or kind in _KIMI_TURNS:
            message_ns = _later(message_ns, stamp)
    if not usable:
        return NativeSession(session_id, protected=True)
    return NativeSession(session_id, activity_ns=activity, message_ns=message_ns)


# --- Grok ---------------------------------------------------------------------

def _parse_grok(ctx: NativeContext) -> NativeSession:
    path = Path(ctx.item.path)
    tail = _tail(path, ctx.state_dir, _GROK_ROOTS)
    if len(tail) < 2 or tail[-1] != 'updates.jsonl':
        raise ValueError('grok_transcript_path_shape')

    session_id = ''
    usable = False
    activity: int | None = None
    message_ns: int | None = None
    for row in ctx.rows():
        params = row.get('params')
        update = params.get('update') if isinstance(params, dict) else None
        method = row.get('method')
        kind = update.get('sessionUpdate') if isinstance(update, dict) else None
        if (
            not isinstance(method, str) or not _GROK_UPDATE.search(method)
            or not isinstance(kind, str) or not kind
        ):
            raise ValueError('grok_event_shape')
        current = _session_id(params.get('sessionId'), 'grok_session_id')
        if session_id and current != session_id:
            raise ValueError('grok_session_identity')
        session_id = current
        stamp = _stamp(row, _TIMES)
        activity = _later(activity, stamp)
        kind = kind.strip().lower().replace('-', '_')
        if kind in _GROK_MESSAGES and _text(update.get('content')).strip():
            message_ns = _later(message_ns, stamp)
            usable = usable or kind == 'user_message_chunk'
    if not session_id:
        raise ValueError('grok_transcript_empty')
    if not usable:
        return NativeSession(session_id, protected=True)
    return NativeSession(session_id, activity_ns=activity, message_ns=message_ns)


# --- Agy ----------------------------------------------------------------------

def _parse_agy(ctx: NativeContext) -> NativeSession:
    path = Path(ctx.item.path)
    tail = _tail(path, ctx.state_dir, _AGY_ROOTS)
    if (
        len(tail) != 4 or tail[1:3] != _AGY_LOGS
        or path.suffix != '.jsonl' or not path.name.startswith('transcript')
    ):
        return NativeSession(path.name, protected=True)
    session_id = _session_id(tail[0], 'agy_conversation_id')

    usable = False
    activity: int | None = None
    message_ns: int | None = None
    for row in ctx.rows():
        source, kind = row.get('source'), row.get('type')
        if not isinstance(source, str) or not isinstance(kind, str) or not kind:
            raise ValueError('agy_event_shape')
        stamp = _stamp(row, ('created_at', 'timestamp'))
        activity = _later(activity, stamp)
        source, kind = source.strip().upper(), kind.strip().upper()
        if source.startswith('USER') and 'USER_INPUT' in kind:
            if _text(row.get('content')).strip():
                usable = True
                message_ns = _later(message_ns, stamp)
        elif (
            source.startswith('MODEL') and kind.endswith('_RESPONSE')
            and str(row.get('status') or '').strip().upper() in ('', 'DONE')
        ):
            message_ns = _later(message_ns, stamp)
    if not usable:
        return NativeSession(session_id, protected=True)
    return NativeSession(session_id, activity_ns=activity, message_ns=message_ns)


_PARSERS = {'kimi': _parse_kimi, 'grok': _parse_grok, 'agy': _parse_agy}


def _text(value: object) -> str:
    """Text carried by a wire content value, in the backend readers' own key order."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return '\n'.join(_text(item) for item in value)
    if isinstance(value, dict):
        return next((found for key in _TEXT_KEYS if (found := _text(value.get(key)))), '')
    return ''


def _stamp(row: dict[str, object], keys: tuple[str, ...]) -> object:
    return next((row[key] for key in keys if row.get(key) not in (None, '')), None)


__all__ = ['parse']
