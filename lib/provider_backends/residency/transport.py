"""Unix-socket transport shared by the residency supervisor and its control clients.

Stdlib only.  Frames are one JSON object per line with a hard size bound;
``peer`` authenticates the local peer with ``SO_PEERCRED`` and ``process``
reads the Linux kernel identity (parent, start time) of a live process.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import stat
import struct
import threading

FRAME_LIMIT = 4 * 1024 * 1024


class Refused(ConnectionError):
    """The supervisor answered with a reason code instead of a result."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def process(pid: int, *, strict: bool = False) -> tuple[int, int]:
    """Return a live process identity. In strict mode propagate unreadable or invalid stat records."""
    try:
        with open(f"/proc/{int(pid)}/stat", "rb") as stream:
            fields = stream.read().rsplit(b")", 1)[1].split()
    except (OSError, IndexError) as exc:
        if strict and not isinstance(exc, (FileNotFoundError, ProcessLookupError)):
            raise
        raise ProcessLookupError from exc
    if fields[0] in (b"Z", b"X", b"x"):
        raise ProcessLookupError
    return int(fields[1]), int(fields[19])


def children(pid: int) -> set[int]:
    """Live direct children of ``pid``, read from ``/proc``."""
    found: set[int] = set()
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            with open(f"/proc/{entry.name}/stat", "rb") as stream:
                fields = stream.read().rsplit(b")", 1)[1].split()
            if fields[0] not in (b"Z", b"X") and int(fields[1]) == pid:
                found.add(int(entry.name))
        except (OSError, IndexError, ValueError):
            continue
    return found



def live_group(group: int) -> bool:
    """A zombie retains its process group ID but cannot perform any work."""
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    for entry in os.scandir('/proc'):
        if not entry.name.isdigit():
            continue
        try:
            with open(f'/proc/{entry.name}/stat', 'rb') as stream:
                fields = stream.read().rsplit(b')', 1)[1].split()
            if int(fields[2]) == group and fields[0] not in (b'Z', b'X', b'x'):
                return True
        except (FileNotFoundError, ProcessLookupError):
            continue
        except (OSError, ValueError, IndexError):
            return True
    return False


def peer(conn: socket.socket) -> int:
    """Pid of a same-uid local peer; anything else raises ``PermissionError``."""
    pid, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.getuid() or pid <= 0:
        raise PermissionError
    return pid


def send(conn: socket.socket, data: dict) -> None:
    conn.sendall(json.dumps(data, separators=(",", ":")).encode() + b"\n")


def receive(conn: socket.socket, limit: int = FRAME_LIMIT) -> dict:
    with conn.makefile("rb") as stream:
        line = stream.readline(limit + 1)
    if not line.endswith(b"\n") or len(line) > limit:
        raise ValueError("truncated_frame")
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("invalid_frame")
    return value


def call(path, request: dict, timeout: float) -> dict:
    """Client side: one request, one response. ``Refused`` carries the reason code."""
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(timeout)
        conn.connect(str(path))
        peer(conn)
        send(conn, request)
        response = receive(conn)
    if "error" in response:
        raise Refused(str(response["error"]))
    return response


def owner_directory(path) -> os.stat_result:
    """The directory holding a socket or state file: ours, and not writable by others."""
    info = Path(path).lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise PermissionError("unsafe_directory")
    return info


def atomic_json(path, value: dict, mode: int = 0o600) -> None:
    """Replace ``path`` with ``value`` completely or not at all."""
    path = Path(path)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident():x}.tmp")
    data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


__all__ = ["FRAME_LIMIT", "Refused", "atomic_json", "call", "children", "owner_directory", "peer", "process",
           "receive", "send"]
