"""Project-local transcript pins. A pin only ever adds protection; it never authorizes deletion."""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from pathlib import Path
import re

from storage.atomic import atomic_write_text

from .agent_history_guards import MAX_METADATA_FILE_BYTES, FileVersion, _safe_read_json_mapping, normalize_agent_name_strict

HISTORY_PINS_FILENAME = 'history-pins.json'
HISTORY_PINS_RECORD_TYPE = 'ccb_history_pins'
HISTORY_PINS_SCHEMA_VERSION = 1

_SESSION_KEY_RE = re.compile(r'^sess-[0-9a-f]{32}$')


def session_key(project_id: str, agent: str, provider: str, rel_path: str) -> str:
    """Opaque project-bound handle for one managed transcript path; content and metadata never change it."""
    identity = json.dumps((agent, provider, rel_path)).encode('ascii')
    return 'sess-' + hashlib.blake2b(identity, key=project_id.encode('ascii'), digest_size=16).hexdigest()


def validate_session_key(value: object) -> str:
    if not isinstance(value, str) or not _SESSION_KEY_RE.fullmatch(value):
        raise ValueError('invalid_session_key: key must be a session key issued by tree_preview')
    return value


def transcript_fingerprint(version: FileVersion, meta_sha256: str | None) -> str:
    """Bind a scanned file version to its verified evidence hash; unverified rows bind the version alone."""
    fields = (version.dev, version.ino, version.size, version.mtime_ns, version.ctime_ns, version.nlink,
              meta_sha256 or 'unverified')
    return 'fp-' + hashlib.sha256('|'.join(map(str, fields)).encode('ascii')).hexdigest()[:32]


def load_history_pins(ccb_dir: Path) -> dict[str, frozenset[str]]:
    """Return pinned session keys per agent, failing closed on anything but a valid store or none at all."""
    status, payload, _raw, _st = _safe_read_json_mapping(Path(ccb_dir) / HISTORY_PINS_FILENAME)
    if status == 'missing':
        return {}
    if status == 'symlink':
        raise RuntimeError('symlink_detected: history pin store is a symlink')
    pins = payload.get('pins') if status == 'ok' and payload is not None else None
    if (payload is None or set(payload) != {'schema_version', 'record_type', 'pins'}
            or type(payload.get('schema_version')) is not int
            or payload.get('schema_version') != HISTORY_PINS_SCHEMA_VERSION
            or payload.get('record_type') != HISTORY_PINS_RECORD_TYPE or not isinstance(pins, dict)):
        raise RuntimeError('history_pins_corrupt: history pin store is unreadable or malformed')
    result: dict[str, frozenset[str]] = {}
    for agent, keys in pins.items():
        try:
            valid = normalize_agent_name_strict(agent) == agent
        except ValueError:
            valid = False
        if (not valid or not isinstance(keys, list) or not keys
                or any(not isinstance(key, str) or not _SESSION_KEY_RE.fullmatch(key) for key in keys)
                or len(set(keys)) != len(keys)):
            raise RuntimeError('history_pins_corrupt: history pin store is unreadable or malformed')
        result[agent] = frozenset(keys)
    return result


def store_history_pins(ccb_dir: Path, pins: Mapping[str, frozenset[str]]) -> None:
    """Atomically replace the project's pin store with canonical sorted content."""
    payload = {
        'schema_version': HISTORY_PINS_SCHEMA_VERSION,
        'record_type': HISTORY_PINS_RECORD_TYPE,
        'pins': {agent: sorted(keys) for agent, keys in sorted(pins.items()) if keys},
    }
    text = json.dumps(payload, sort_keys=True, separators=(',', ':')) + '\n'
    if len(text) > MAX_METADATA_FILE_BYTES:
        raise RuntimeError('history_pin_limit: too many pinned transcripts')
    atomic_write_text(Path(ccb_dir) / HISTORY_PINS_FILENAME, text)


__all__ = [
    'HISTORY_PINS_FILENAME',
    'HISTORY_PINS_RECORD_TYPE',
    'HISTORY_PINS_SCHEMA_VERSION',
    'load_history_pins',
    'session_key',
    'store_history_pins',
    'transcript_fingerprint',
    'validate_session_key',
]
