"""Exact native transcript checkpoint for the opt-in managed OMP sleep/wake path.

``checkpoint(probe, work_dir=..., session_dir=...)`` turns one live native
observation (``session_id``, ``leaf_id``, ``session_path``) into the identity
of the transcript ``omp --resume`` reloads, or raises ``ValueError`` when it is
untrusted or not checkpointable and ``OSError`` when it cannot be read. A
parent keeps the identity across a cooperative exit and compares it with the
one taken after the exact resume.

A native journal is one JSON object per line: an optional fixed 256-byte
``title`` slot, the ``session`` header, then tree entries (``id`` /
``parentId``, plus ``activeLeafId`` on records written off the active branch).
OMP rewrites bookkeeping across exit and resume that is not conversation
history, so the fingerprint leaves it out:

* the title slot and the header ``title`` / ``titleSource`` folded from it;
* the ``session_exit`` and ``session_activation`` custom markers OMP appends
  itself on dispose and at process start.

Everything else is exact: the managed path (no symlink, a direct child of the
session dir named after the session), header identity, version and cwd, and
well-formed records with a closed entry tree. A native continuation must
contain its full transcript in this file. The fingerprint includes the parent
identity, and the probe must match the latest real leaf under OMP's replay
rules. ``leaf_id`` echoes the probe; ``history_leaf_id`` is that
leaf with lifecycle markers peeled, so it and ``fingerprint`` stay equal
across sleep and wake while ``leaf_id`` may advance by those markers.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from provider_backends.pi.session import validate_native_session_binding
from project.identity import normalize_work_dir

_SCHEMA_VERSION = 1
_CURRENT_SESSION_VERSION = 3
_TITLE_SLOT_BYTES = 256
_TITLE_SOURCES = frozenset({"auto", "user"})
# A fork, inherited prefix or recorded move can depend on another file.
_OTHER_LINEAGE_KEYS = ("forkTrigger", "forkedAt", "branchOf", "inheritedThroughEntryId", "forkBaseline")
# OMP appends these itself on dispose and at process start; neither carries
# conversation, and both land between a pre-exit probe and the next one.
_LIFECYCLE_MARKERS = frozenset({"session_exit", "session_activation"})
_PROBE_KEYS = ("session_id", "leaf_id", "session_path")
_DOMAIN = b"ccb omp checkpoint 1\n"


def checkpoint(probe: dict, *, work_dir: Path, session_dir: Path) -> dict:
    session_id, leaf_id, session_path = _probe_identity(probe)
    valid, reason = validate_native_session_binding(
        session_id=session_id,
        session_path=Path(session_path),
        work_dir=work_dir,
        session_dir=session_dir,
        allow_omp_title_slot=True,
    )
    if not valid:
        raise ValueError(f"omp_checkpoint_{reason}")
    # Read the validated path itself; a link swapped in after the check must not be followed.
    descriptor = os.open(session_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        stream = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    with stream:
        return _identify(stream, session_id=session_id, leaf_id=leaf_id, session_path=session_path, work_dir=work_dir)


def _probe_identity(probe: dict) -> tuple[str, str, str]:
    if not isinstance(probe, dict):
        raise ValueError("omp_checkpoint_probe_invalid")
    values = []
    for key in _PROBE_KEYS:
        value = probe.get(key)
        if not isinstance(value, str) or not value or value != value.strip() or "\x00" in value:
            raise ValueError("omp_checkpoint_probe_invalid")
        values.append(value)
    session_path = values[2]
    path = Path(session_path)
    if not path.is_absolute() or str(path) != session_path or ".." in path.parts:
        raise ValueError("omp_checkpoint_probe_invalid")
    return values[0], values[1], session_path


def _identify(
    stream: BinaryIO, *, session_id: str, leaf_id: str, session_path: str, work_dir: Path,
) -> dict:
    lines = iter(stream)
    first = next(lines, None)
    record = _record(first)
    if record.get("type") == "title":
        if len(first) != _TITLE_SLOT_BYTES:
            raise ValueError("omp_checkpoint_title_slot_invalid")
        _require_title_slot(record)
        record = _record(next(lines, None))
    continuation = _require_header(record, session_id=session_id, work_dir=work_dir)

    digest = hashlib.sha256(_DOMAIN)
    digest.update(session_id.encode("ascii"))
    digest.update(b"\n")
    if continuation is not None:
        digest.update(f"continuation\n{continuation}\n".encode("ascii"))
    # entry id -> (parent id, leaf selected when this record replays, lifecycle marker)
    tree: dict[str, tuple[str | None, str | None, bool]] = {}
    replay_leaf: str | None = None
    for raw in lines:
        entry = _record(raw)
        node = _entry_node(entry, tree)
        tree[entry["id"]] = node
        replay_leaf = node[1]
        if not node[2]:
            digest.update(json.dumps(entry, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii"))
            digest.update(b"\n")

    if not tree:
        raise ValueError("omp_checkpoint_transcript_empty")
    if leaf_id not in tree:
        raise ValueError("omp_checkpoint_leaf_mismatch")
    history_leaf = _history_leaf(replay_leaf, tree)
    if _history_leaf(leaf_id, tree) != history_leaf:
        raise ValueError("omp_checkpoint_leaf_mismatch")
    if history_leaf is None:
        raise ValueError("omp_checkpoint_transcript_empty")
    digest.update(b"leaf\n")
    digest.update(history_leaf.encode("utf-8"))
    digest.update(b"\n")
    return {
        "schema_version": _SCHEMA_VERSION,
        "session_path": session_path,
        "session_id": session_id,
        "leaf_id": leaf_id,
        "history_leaf_id": history_leaf,
        "fingerprint": digest.hexdigest(),
    }


def _record(raw: bytes | None) -> dict:
    if raw is None or not raw.endswith(b"\n"):
        raise ValueError("omp_checkpoint_record_malformed")
    try:
        value = json.loads(raw[:-1].decode("utf-8"), parse_constant=_reject_constant)
    except ValueError:
        raise ValueError("omp_checkpoint_record_malformed") from None
    if not isinstance(value, dict):
        raise ValueError("omp_checkpoint_record_malformed")
    return value


def _reject_constant(_name: str) -> None:
    raise ValueError("omp_checkpoint_record_malformed")


def _require_title_slot(record: dict) -> None:
    version = record.get("v")
    source = record.get("source")
    if (
        type(version) is not int or version != 1
        or any(not isinstance(record.get(key), str) for key in ("title", "updatedAt", "pad"))
        or ("source" in record and (not isinstance(source, str) or source not in _TITLE_SOURCES))
    ):
        raise ValueError("omp_checkpoint_title_slot_invalid")


def _require_header(record: dict, *, session_id: str, work_dir: Path) -> str | None:
    if record.get("type") != "session":
        raise ValueError("omp_checkpoint_header_invalid")
    if record.get("id") != session_id:
        raise ValueError("omp_checkpoint_native_session_header_mismatch")
    cwd = record.get("cwd")
    if (
        not isinstance(cwd, str) or not cwd or not Path(cwd).is_absolute()
        or normalize_work_dir(cwd) != normalize_work_dir(work_dir)
    ):
        raise ValueError("omp_checkpoint_native_work_dir_mismatch")
    version = record.get("version")
    if type(version) is not int or version != _CURRENT_SESSION_VERSION:
        raise ValueError("omp_checkpoint_header_version_unsupported")
    moved = record.get("previousSessionFiles")
    if (
        any(record.get(key) is not None for key in _OTHER_LINEAGE_KEYS)
        or (moved is not None and (not isinstance(moved, list) or moved))
    ):
        raise ValueError("omp_checkpoint_session_lineage")
    parent, continuation = record.get("parentSession"), record.get("continuationOf")
    if parent is None and continuation is None:
        return None
    if isinstance(parent, str) and parent == continuation and parent != session_id:
        try:
            if str(UUID(parent)) == parent:
                return parent
        except ValueError:
            pass
    raise ValueError("omp_checkpoint_session_lineage")


def _entry_node(entry: dict, tree: dict[str, tuple[str | None, str | None, bool]]) -> tuple[str | None, str | None, bool]:
    kind = entry.get("type")
    entry_id = entry.get("id")
    parent = entry.get("parentId")
    if (
        not isinstance(kind, str) or not kind or kind in ("session", "title")
        or not isinstance(entry_id, str) or not entry_id or entry_id in tree
        or (parent is not None and (not isinstance(parent, str) or not parent or parent not in tree))
    ):
        raise ValueError("omp_checkpoint_entry_tree_invalid")
    custom = entry.get("customType")
    marker = kind == "custom" and isinstance(custom, str) and custom in _LIFECYCLE_MARKERS
    if "activeLeafId" not in entry:
        return parent, entry_id, marker
    active = entry["activeLeafId"]
    if active is None:
        return parent, None, marker
    if not isinstance(active, str) or not active or active not in tree:
        raise ValueError("omp_checkpoint_entry_tree_invalid")
    return parent, active, marker


def _history_leaf(leaf: str | None, tree: dict[str, tuple[str | None, str | None, bool]]) -> str | None:
    while leaf is not None and tree[leaf][2]:
        leaf = tree[leaf][0]
    return leaf


__all__ = ["checkpoint"]
