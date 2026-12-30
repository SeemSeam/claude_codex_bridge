"""Run the configured editor, or answer a CCB-owned native composer request."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shlex
import socket
import stat
import sys

if __package__ in {None, ''}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from provider_backends.residency import transport

EMPTY = hashlib.sha256(b'').hexdigest()
_EDITOR_LIMIT = 1024 * 1024
_RELAY_ENV = 'CCB_NATIVE_FRONTEND_RELAY'
_SOCKET_ENV = 'CCB_NATIVE_FRONTEND_SOCKET'
_ORIGINAL_EDITOR_ENV = 'CCB_NATIVE_FRONTEND_EDITOR'


def editor_env(endpoint):
    original = os.environ.get('VISUAL') or os.environ.get('EDITOR') or 'vi'
    editor = shlex.join([sys.executable, '-I', __file__])
    return {**os.environ, 'VISUAL': editor, 'EDITOR': editor, _ORIGINAL_EDITOR_ENV: original,
            _SOCKET_ENV: str(endpoint), _RELAY_ENV: str(os.getpid())}


def _owned_relay(pid):
    if str(pid) != os.environ.get(_RELAY_ENV):
        return False
    parent = os.getppid()
    for _ in range(8):
        if parent == pid:
            return True
        if parent <= 1:
            return False
        parent, _ = transport.process(parent)
    return False


def edit(path, conn):
    request = transport.receive(conn, limit=8 * _EDITOR_LIMIT)
    expected = request.get('expected')
    with os.fdopen(os.open(path, os.O_RDWR | os.O_NOFOLLOW), 'r+b') as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > _EDITOR_LIMIT:
            return transport.send(conn, {'state': 'unknown'})
        before = file.read(_EDITOR_LIMIT + 1)
        if len(before) > _EDITOR_LIMIT:
            return transport.send(conn, {'state': 'unknown'})
        digest = hashlib.sha256(before).hexdigest()
        if expected is None:
            return transport.send(conn, {'state': 'observed', 'empty': not before})
        if digest != expected:
            return transport.send(conn, {'state': 'draft_conflict'})
        after = request['draft'].encode('utf-8')
        if len(after) > _EDITOR_LIMIT:
            return transport.send(conn, {'state': 'draft_too_large'})
        if before != after:
            file.seek(0)
            file.write(after)
            file.truncate()
            file.flush()
        transport.send(conn, {'state': 'updated', 'digest': hashlib.sha256(after).hexdigest()})


def main():
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(4)
        try:
            conn.connect(os.environ[_SOCKET_ENV])
        except (FileNotFoundError, ConnectionRefusedError):
            if not sys.argv[1:]:
                return 1
            editor = shlex.split(os.environ[_ORIGINAL_EDITOR_ENV])
            os.execvp(editor[0], [*editor, *sys.argv[1:]])
        if len(sys.argv) != 2 or not _owned_relay(transport.peer(conn)):
            return 1
        edit(sys.argv[1], conn)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError):
        sys.exit(1)
