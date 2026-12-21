"""Bounded, nofollow Codex transcript activity extraction for history retention."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
import errno
import json
import os
from pathlib import Path
import re
import stat

from .agent_history_guards import (
    FileVersion,
    MAX_CODEX_META_LINE_BYTES,
    MAX_CODEX_META_SCAN_FILES,
    TranscriptRecord,
    _stat_version,
)

MAX_CODEX_ACTIVITY_FILES = MAX_CODEX_META_SCAN_FILES
MAX_CODEX_ACTIVITY_FILE_BYTES = 32 * 1024 * 1024
MAX_CODEX_ACTIVITY_TOTAL_BYTES = 128 * 1024 * 1024
MAX_CODEX_ACTIVITY_LINE_BYTES = 4 * 1024 * 1024
MAX_CODEX_ACTIVITY_LINES_PER_FILE = 100_000

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_ISO_TIMESTAMP_RE = re.compile(
    r'^(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?([Zz]|[+-]\d{2}:\d{2})$'
)

_HOUSEKEEPING_EVENT_MSG_TYPES = frozenset(
    {
        'deprecation_notice',
        'mcp_startup_complete',
        'mcp_startup_update',
        'session_configured',
        'shutdown_complete',
        'thread_name_updated',
        'token_count',
    }
)
_NON_CONVERSATION_ROLES = frozenset({'developer', 'system'})
_TEXT_CONTENT_TYPES = frozenset({'input_text', 'output_text', 'text'})


def _parse_rfc3339_ns(value: object) -> int:
    if not isinstance(value, str):
        raise RuntimeError('codex_lineage_unverifiable: invalid event timestamp')
    text = value.strip()
    match = _ISO_TIMESTAMP_RE.fullmatch(text)
    if match is None:
        raise RuntimeError('codex_lineage_unverifiable: invalid event timestamp')
    year, month, day, hour, minute, second, frac, tz_token = match.groups()
    if tz_token in ('Z', 'z'):
        tz = timezone.utc
    else:
        tz_hours = int(tz_token[1:3])
        tz_minutes = int(tz_token[4:6])
        if tz_hours > 23 or tz_minutes > 59:
            raise RuntimeError('codex_lineage_unverifiable: invalid event timestamp')
        offset = timedelta(hours=tz_hours, minutes=tz_minutes)
        tz = timezone(offset if tz_token[0] == '+' else -offset)
    try:
        dt = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second), tzinfo=tz)
        delta = dt.astimezone(timezone.utc) - _EPOCH_UTC
    except (ValueError, OverflowError) as exc:
        raise RuntimeError('codex_lineage_unverifiable: invalid event timestamp') from exc
    whole_seconds = delta.days * 86400 + delta.seconds
    if whole_seconds < 0:
        raise RuntimeError('codex_lineage_unverifiable: invalid event timestamp')
    frac_ns = int(frac.ljust(9, '0')) if frac else 0
    return whole_seconds * 1_000_000_000 + frac_ns


def _extract_record_timestamp_ns(
    record: dict[str, object],
    payload: dict[str, object] | None,
) -> int | None:
    best: int | None = None
    if 'timestamp' in record:
        best = _parse_rfc3339_ns(record['timestamp'])
    if payload is not None and 'timestamp' in payload:
        payload_ts = _parse_rfc3339_ns(payload['timestamp'])
        best = payload_ts if best is None else max(best, payload_ts)
    return best


def _has_nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _has_message_content(mapping: dict[str, object]) -> bool:
    if _has_nonempty_str(mapping.get('text')) or _has_nonempty_str(mapping.get('message')):
        return True
    content = mapping.get('content')
    if _has_nonempty_str(content):
        return True
    if not isinstance(content, list):
        return False
    for part in content:
        if _has_nonempty_str(part):
            return True
        if not isinstance(part, dict):
            continue
        if (
            _has_nonempty_str(part.get('text'))
            or _has_nonempty_str(part.get('input_text'))
            or _has_nonempty_str(part.get('output_text'))
        ):
            return True
        part_type = part.get('type')
        if isinstance(part_type, str):
            normalized_type = part_type.strip().lower()
            if normalized_type and normalized_type not in _TEXT_CONTENT_TYPES:
                return True
    return False


def _is_housekeeping_record(
    record: dict[str, object],
    payload: dict[str, object] | None,
) -> bool:
    entry_type = record.get('type')
    if not isinstance(entry_type, str):
        return False
    normalized_type = entry_type.strip().lower()
    if normalized_type in ('session_meta', 'turn_context'):
        return True
    if normalized_type == 'event_msg':
        if payload is None:
            return False
        payload_type = payload.get('type')
        return isinstance(payload_type, str) and payload_type.strip().lower() in _HOUSEKEEPING_EVENT_MSG_TYPES
    if normalized_type == 'response_item':
        if payload is None:
            return False
        payload_type = payload.get('type')
        if not isinstance(payload_type, str) or payload_type.strip().lower() != 'message':
            return False
        role = payload.get('role')
        normalized_role = role.strip().lower() if isinstance(role, str) else ''
        if normalized_role in _NON_CONVERSATION_ROLES:
            return True
        if normalized_role in ('user', 'assistant'):
            return not _has_message_content(payload)
        return False
    if normalized_type == 'message':
        role = record.get('role')
        normalized_role = role.strip().lower() if isinstance(role, str) else ''
        if normalized_role in _NON_CONVERSATION_ROLES:
            return True
        return not _has_message_content(record)
    return False


def _inspect_codex_transcript(
    item: TranscriptRecord,
    *,
    remaining_total_bytes: int,
    max_file_bytes: int,
    max_line_bytes: int,
    max_lines_per_file: int,
) -> tuple[int, bool, int | None, int]:
    path = item.path
    expected_version = item.version
    try:
        pre_st = os.lstat(path)
    except FileNotFoundError as exc:
        raise RuntimeError('candidate_modified_or_missing: codex transcript is missing') from exc
    except PermissionError as exc:
        raise RuntimeError('permission_denied: unable to stat codex transcript') from exc
    except OSError as exc:
        raise RuntimeError('codex_lineage_unverifiable: unable to stat codex transcript') from exc

    if stat.S_ISLNK(pre_st.st_mode):
        raise RuntimeError('symlink_detected: codex transcript path is a symlink')
    if not stat.S_ISREG(pre_st.st_mode):
        raise RuntimeError('candidate_modified_or_missing: codex transcript is not a regular file')
    if _stat_version(pre_st) != expected_version:
        raise RuntimeError('candidate_modified_or_missing: codex transcript changed before activity scan')

    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, 'O_NONBLOCK', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise RuntimeError('candidate_modified_or_missing: codex transcript disappeared') from exc
    except PermissionError as exc:
        raise RuntimeError('permission_denied: unable to open codex transcript') from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise RuntimeError('symlink_detected: codex transcript path is a symlink') from exc
        raise RuntimeError('codex_lineage_unverifiable: unable to open codex transcript') from exc

    bytes_read = 0
    line_count = 0
    saw_header = False
    meta_ts_ns: int | None = None
    max_housekeeping_ts_ns: int | None = None
    verified_message_ns: int | None = None
    has_conversation = False
    max_conv_ts_ns: int | None = None
    has_unknown_conv_ts = False

    def _consume_line(raw_line: bytes) -> None:
        nonlocal saw_header, meta_ts_ns, max_housekeeping_ts_ns, verified_message_ns
        nonlocal has_conversation, max_conv_ts_ns, has_unknown_conv_ts

        if b'\x00' in raw_line:
            raise RuntimeError('codex_lineage_unverifiable: codex transcript contains null bytes')
        try:
            text = raw_line.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise RuntimeError('codex_lineage_unverifiable: codex transcript is not valid utf-8') from exc
        stripped = text.strip()

        if not saw_header:
            if not stripped:
                raise RuntimeError('codex_lineage_unverifiable: codex transcript is missing session_meta header')
            try:
                header = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise RuntimeError('codex_lineage_unverifiable: codex transcript header is invalid json') from exc
            if not isinstance(header, dict) or header.get('type') != 'session_meta':
                raise RuntimeError('codex_lineage_unverifiable: codex transcript header is not session_meta')
            header_payload = header.get('payload')
            if not isinstance(header_payload, dict):
                raise RuntimeError('codex_lineage_unverifiable: codex transcript header payload is invalid')
            header_ts = _extract_record_timestamp_ns(header, header_payload)
            if header_ts is not None:
                meta_ts_ns = header_ts
                max_housekeeping_ts_ns = header_ts
            saw_header = True
            return

        if not stripped:
            return

        try:
            entry = json.loads(stripped)
        except json.JSONDecodeError:
            # An unrecognized legacy body may still contain a conversation.
            has_conversation = True
            has_unknown_conv_ts = True
            return

        if not isinstance(entry, dict):
            has_conversation = True
            has_unknown_conv_ts = True
            return

        raw_payload = entry.get('payload')
        payload = raw_payload if isinstance(raw_payload, dict) else None
        ts_ns = _extract_record_timestamp_ns(entry, payload)
        if _is_housekeeping_record(entry, payload):
            if ts_ns is not None:
                max_housekeeping_ts_ns = ts_ns if max_housekeeping_ts_ns is None else max(max_housekeeping_ts_ns, ts_ns)
            return

        has_conversation = True
        if ts_ns is None:
            has_unknown_conv_ts = True
        else:
            max_conv_ts_ns = ts_ns if max_conv_ts_ns is None else max(max_conv_ts_ns, ts_ns)
            # A task event or a touched legacy file must not displace the most
            # recent independently identifiable user/assistant message.
            if entry.get('type') == 'message' or (
                payload and payload.get('type') in ('message', 'user_message', 'agent_message', 'assistant_message')
                and _has_message_content(payload)
            ):
                verified_message_ns = max(verified_message_ns or 0, ts_ns)

    try:
        try:
            fst_before = os.fstat(fd)
        except OSError as exc:
            raise RuntimeError('codex_lineage_unverifiable: unable to stat opened codex transcript') from exc
        if not stat.S_ISREG(fst_before.st_mode) or _stat_version(fst_before) != expected_version:
            raise RuntimeError('candidate_modified_or_missing: codex transcript version changed on open')

        file_size = expected_version.size
        file_budget = min(max_file_bytes, remaining_total_bytes)
        if file_size > file_budget:
            raise RuntimeError('incomplete_evidence: codex transcript activity byte budget exhausted')
        if file_size == 0:
            raise RuntimeError('codex_lineage_unverifiable: codex transcript is empty')

        try:
            with os.fdopen(fd, 'rb', closefd=False) as stream:
                while True:
                    limit = max_line_bytes if saw_header else min(MAX_CODEX_META_LINE_BYTES, max_line_bytes)
                    line = stream.readline(limit + 2)
                    if not line:
                        break
                    bytes_read += len(line)
                    line_count += 1
                    if bytes_read > file_size:
                        raise RuntimeError('candidate_modified_or_missing: codex transcript grew during activity scan')
                    if len(line) - int(line.endswith(b'\n')) > limit or line_count > max_lines_per_file:
                        raise RuntimeError('incomplete_evidence: codex transcript line budget exhausted')
                    _consume_line(line)
        except OSError as exc:
            raise RuntimeError('codex_lineage_unverifiable: unable to read codex transcript') from exc

        if bytes_read != file_size:
            raise RuntimeError('candidate_modified_or_missing: codex transcript size changed during activity scan')
        if not saw_header:
            raise RuntimeError('codex_lineage_unverifiable: codex transcript is missing session_meta header')

        try:
            fst_after = os.fstat(fd)
        except OSError as exc:
            raise RuntimeError('codex_lineage_unverifiable: unable to re-stat opened codex transcript') from exc
        if not stat.S_ISREG(fst_after.st_mode) or _stat_version(fst_after) != expected_version:
            raise RuntimeError('candidate_modified_or_missing: codex transcript changed during activity scan')
    finally:
        os.close(fd)

    try:
        post_st = os.lstat(path)
    except FileNotFoundError as exc:
        raise RuntimeError('candidate_modified_or_missing: codex transcript disappeared during activity scan') from exc
    except OSError as exc:
        raise RuntimeError('codex_lineage_unverifiable: unable to re-stat codex transcript') from exc
    if stat.S_ISLNK(post_st.st_mode):
        raise RuntimeError('symlink_detected: codex transcript replaced with symlink during activity scan')
    if not stat.S_ISREG(post_st.st_mode) or _stat_version(post_st) != expected_version:
        raise RuntimeError('candidate_modified_or_missing: codex transcript replaced during activity scan')

    mtime_ns = expected_version.mtime_ns
    if has_conversation:
        activity_ns = max(meta_ts_ns or 0, max_conv_ts_ns or 0, mtime_ns if has_unknown_conv_ts else 0)
    else:
        activity_ns = max_housekeeping_ts_ns if max_housekeeping_ts_ns is not None else mtime_ns
    return activity_ns, not has_conversation, verified_message_ns, bytes_read


def codex_activity_ns(
    items: Sequence[TranscriptRecord],
    *,
    inactive: set[Path] | None = None,
    verified_messages: dict[Path, int] | None = None,
    max_files: int | None = None,
    max_file_bytes: int | None = None,
    max_total_bytes: int | None = None,
    max_line_bytes: int | None = None,
    max_lines_per_file: int | None = None,
) -> dict[Path, int]:
    """Return conservative Codex conversation activity timestamps (ns) keyed by item.path.

    When ``inactive`` is provided, paths with no actual conversation (header-only or only
    recognized non-message housekeeping events) are added to it on success.
    ``verified_messages`` receives only independently timestamped message activity.
    """
    if not hasattr(os, 'O_NOFOLLOW'):
        raise RuntimeError('platform_unsupported: O_NOFOLLOW is unavailable for safe transcript reads')

    file_limit = MAX_CODEX_ACTIVITY_FILES if max_files is None else max_files
    file_byte_limit = MAX_CODEX_ACTIVITY_FILE_BYTES if max_file_bytes is None else max_file_bytes
    total_byte_limit = MAX_CODEX_ACTIVITY_TOTAL_BYTES if max_total_bytes is None else max_total_bytes
    line_byte_limit = MAX_CODEX_ACTIVITY_LINE_BYTES if max_line_bytes is None else max_line_bytes
    line_count_limit = MAX_CODEX_ACTIVITY_LINES_PER_FILE if max_lines_per_file is None else max_lines_per_file

    if file_limit < 0 or file_byte_limit <= 0 or total_byte_limit <= 0 or line_byte_limit <= 0 or line_count_limit <= 0:
        raise RuntimeError('incomplete_evidence: invalid codex activity scan budget')
    if len(items) > file_limit:
        raise RuntimeError('incomplete_evidence: codex transcript activity file budget exhausted')

    result: dict[Path, int] = {}
    seen_versions: dict[Path, FileVersion] = {}
    found_inactive: set[Path] = set()
    messages: dict[Path, int] = {}
    remaining_total_bytes = total_byte_limit

    for item in items:
        if item.provider != 'codex':
            raise ValueError('invalid_history_provider: codex_activity_ns accepts codex transcripts only')
        previous_version = seen_versions.get(item.path)
        if previous_version is not None:
            if previous_version != item.version:
                raise RuntimeError('candidate_modified_or_missing: conflicting versions for codex transcript')
            continue
        activity_ns, is_inactive, message_ns, bytes_read = _inspect_codex_transcript(
            item,
            remaining_total_bytes=remaining_total_bytes,
            max_file_bytes=file_byte_limit,
            max_line_bytes=line_byte_limit,
            max_lines_per_file=line_count_limit,
        )
        remaining_total_bytes -= bytes_read
        seen_versions[item.path] = item.version
        result[item.path] = activity_ns
        if message_ns is not None:
            messages[item.path] = message_ns
        if is_inactive:
            found_inactive.add(item.path)

    if inactive is not None:
        inactive.update(found_inactive)
    if verified_messages is not None:
        verified_messages.update(messages)
    return result


__all__ = [
    'MAX_CODEX_ACTIVITY_FILES',
    'MAX_CODEX_ACTIVITY_FILE_BYTES',
    'MAX_CODEX_ACTIVITY_LINE_BYTES',
    'MAX_CODEX_ACTIVITY_LINES_PER_FILE',
    'MAX_CODEX_ACTIVITY_TOTAL_BYTES',
    'codex_activity_ns',
]
