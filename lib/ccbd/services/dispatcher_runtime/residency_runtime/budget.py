from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

from ccbd.system import current_uid

try:
    import fcntl  # type: ignore
except ModuleNotFoundError:  # pragma: no cover - exercised on native Windows
    fcntl = None

try:
    import msvcrt  # type: ignore
except ModuleNotFoundError:  # pragma: no cover - exercised on POSIX
    msvcrt = None

PROJECT_ACTIVATION_SLOTS = 1
HOST_ACTIVATION_SLOTS_PER_USER = 2
_DIRECTORY_MODE = 0o700
_SLOT_FILE_MODE = 0o600


def host_budget_directory() -> Path:
    """Per-user directory shared by every project daemon of one OS user on this host."""
    root = Path(os.environ.get('XDG_RUNTIME_DIR') or tempfile.gettempdir())
    uid = current_uid()
    return root / 'ccb-runtime' / (f'residency-{uid}' if uid >= 0 else 'residency')


class SlotLease:
    """One held budget slot. Release is idempotent; the kernel also drops it when the process dies."""

    def __init__(self, handle: int) -> None:
        self._handle = handle

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            _unlock(handle)
        finally:
            os.close(handle)

    def __enter__(self) -> 'SlotLease':
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


class SlotBudget:
    """Counting semaphore across processes, built from advisory file locks.

    ``slots`` lock files live in ``directory``. A slot is free while its lock can
    be taken, and the lock belongs to the holder's process, so a crashed holder
    never leaks a slot. ``state`` tells why the last acquire failed: ``busy``
    when every slot is held, ``unavailable`` when the directory or a slot file
    cannot be trusted; both defer the attempt instead of exceeding the budget.
    """

    def __init__(self, directory: Path, *, slots: int, uid: int | None = None) -> None:
        if int(slots) <= 0:
            raise ValueError('slots must be positive')
        self._directory = Path(directory)
        self._slots = int(slots)
        self._uid = current_uid() if uid is None else int(uid)
        self.state = 'ready'

    def try_acquire(self) -> SlotLease | None:
        if not self._directory_is_safe():
            self.state = 'unavailable'
            return None
        unavailable = False
        for index in range(self._slots):
            lease, unavailable = self._try_slot(self._directory / f'slot-{index}.lock')
            if lease is not None:
                self.state = 'acquired'
                return lease
        self.state = 'unavailable' if unavailable else 'busy'
        return None

    def _directory_is_safe(self) -> bool:
        try:
            self._directory.mkdir(mode=_DIRECTORY_MODE, parents=True, exist_ok=True)
            info = self._directory.stat()
        except OSError:
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False
        if os.name != 'nt' and info.st_mode & 0o077:
            return False
        return self._uid < 0 or info.st_uid == self._uid

    def _try_slot(self, path: Path) -> tuple[SlotLease | None, bool]:
        flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
        try:
            handle = os.open(path, flags, _SLOT_FILE_MODE)
        except OSError:
            return None, True
        try:
            info = os.fstat(handle)
            unsafe = not stat.S_ISREG(info.st_mode) or (self._uid >= 0 and info.st_uid != self._uid)
            locked = False if unsafe else _try_lock(handle)
        except BaseException:
            os.close(handle)
            raise
        if not locked:
            os.close(handle)
            return None, unsafe
        return SlotLease(handle), False


def _try_lock(handle: int) -> bool:
    if fcntl is not None:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True
    if msvcrt is None:
        return False
    try:
        if os.fstat(handle).st_size < 1:
            os.lseek(handle, 0, os.SEEK_SET)
            os.write(handle, b'\0')
        os.lseek(handle, 0, os.SEEK_SET)
        msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
    except OSError:
        return False
    return True


def _unlock(handle: int) -> None:
    if fcntl is not None:
        fcntl.flock(handle, fcntl.LOCK_UN)
        return
    if msvcrt is None:
        return
    os.lseek(handle, 0, os.SEEK_SET)
    msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)


__all__ = [
    'HOST_ACTIVATION_SLOTS_PER_USER',
    'PROJECT_ACTIVATION_SLOTS',
    'SlotBudget',
    'SlotLease',
    'host_budget_directory',
]
