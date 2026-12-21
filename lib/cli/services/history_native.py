"""Bounded, descriptor-relative reads shared by native history adapters."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import stat
from typing import Iterator

from .agent_history_guards import (
    FileVersion, TranscriptRecord, _open_parent_dir_fd_nofollow, _stat_version, _unique_object,
)
from .history_activity import _parse_rfc3339_ns


@dataclass(frozen=True)
class NativeSession:
    session_id: str
    activity_ns: int | None = None
    parents: tuple[str, ...] = ()
    protected: bool = False
    # Conversation time is independent of file touches, titles and bookkeeping.
    message_ns: int | None = None


def timestamp_ns(value: object) -> int:
    if isinstance(value, str):
        try:
            return _parse_rfc3339_ns(value)
        except RuntimeError as exc:
            raise ValueError('invalid timestamp') from exc
    if type(value) not in (int, float) or not 0 <= value < 253402300800000:
        raise ValueError('invalid timestamp')
    return int(value * (1_000_000 if value >= 100_000_000_000 else 1_000_000_000))


def _invalid_constant(token: str) -> None:
    raise ValueError('non-finite JSON number')


def _object(data: bytes) -> dict[str, object]:
    obj = json.loads(data.decode('utf-8'), object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    if not isinstance(obj, dict):
        raise ValueError('expected JSON object')
    return obj


def json_rows(data: bytes) -> Iterator[dict[str, object]]:
    for number, line in enumerate(BytesIO(data), 1):
        if number > 100_000 or len(line) > 4 * 1024 * 1024:
            raise ValueError('history line budget exceeded')
        if line.strip():
            yield _object(line)


@dataclass
class EvidenceReader:
    remaining: int = 128 * 1024 * 1024
    signatures: dict[Path, tuple[FileVersion, str] | None] = field(default_factory=dict)
    _sidecars: dict[Path, bytes | None] = field(default_factory=dict, repr=False)
    _documents: dict[Path, dict[str, object]] = field(default_factory=dict, repr=False)

    def read(self, root: Path, path: Path, limit: int, expected: FileVersion | None = None) -> bytes | None:
        if '..' in path.parts or not path.is_relative_to(root) or not root.is_absolute():
            raise ValueError('unmanaged evidence')
        if path in self._sidecars and expected is None:
            return self._sidecars[path]
        parent, name = _open_parent_dir_fd_nofollow(root, path)
        if parent is None or name is None:
            raise ValueError('unsafe evidence directory')
        try:
            try:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            except FileNotFoundError:
                if expected is not None:
                    raise ValueError('missing transcript') from None
                self.signatures[path] = self._sidecars[path] = None
                return None
            with os.fdopen(fd, 'rb') as stream:
                st = os.fstat(fd)
                version = _stat_version(st)
                if (not stat.S_ISREG(st.st_mode) or version.nlink != 1 or version.size > min(limit, self.remaining)
                        or (expected is not None and version != expected)):
                    raise ValueError('unverifiable evidence file')
                data = stream.read(version.size + 1)
                if len(data) != version.size or _stat_version(os.fstat(fd)) != version:
                    raise ValueError('evidence changed during read')
                self.remaining -= len(data)
                self.signatures[path] = (version, 'file:' + hashlib.sha256(data).hexdigest())
                if expected is None:
                    self._sidecars[path] = data
                return data
        finally:
            os.close(parent)


@dataclass
class NativeContext:
    item: TranscriptRecord
    project_root: Path
    state_dir: Path
    binding: dict[str, object]
    reader: EvidenceReader = field(default_factory=EvidenceReader)
    _data: bytes = field(init=False, repr=False)

    def __post_init__(self) -> None:
        data = self.reader.read(self.state_dir, self.item.path, 32 * 1024 * 1024, self.item.version)
        if data is None or (not data and self.item.provider != 'claude'):
            raise ValueError('empty transcript')
        self._data = data

    def rows(self) -> Iterator[dict[str, object]]:
        return json_rows(self._data)

    def document(self) -> dict[str, object]:
        return _object(self._data)

    def marker(self, path: Path) -> str | None:
        data = self.reader.read(self.state_dir, path, 16 * 1024)
        return None if data is None else data.decode('utf-8').strip()

    def sidecar(self, path: Path) -> dict[str, object] | None:
        if path not in self.reader._documents:
            data = self.reader.read(self.state_dir, path, 8 * 1024 * 1024)
            if data is None:
                return None
            self.reader._documents[path] = _object(data)
        return self.reader._documents[path]
