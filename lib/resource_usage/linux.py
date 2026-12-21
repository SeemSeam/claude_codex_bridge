"""Targeted, read-only Linux ``/proc`` process sampler for R1 memory accounting.

Reads only the explicit target process under ``<proc_root>/<pid>`` after
verifying current-user ownership via ``fstat(dir_fd).st_uid``:

- ``<proc_root>/stat`` (once per instance, lazily) for ``btime``.
- ``<proc_root>/<pid>/stat`` for ``(pid, ppid, starttime, comm)``.
- ``<proc_root>/<pid>/task/*/children`` for direct child PIDs across threads.
- ``<proc_root>/<pid>/smaps_rollup`` for ``Rss``, ``Pss``, and ``SwapPss``.

Never scans ``/proc``, never spawns subprocesses, never writes, and never
touches ``cmdline`` or ``environ``.
"""

from __future__ import annotations

import errno
import math
import os
from pathlib import Path
import stat

from .process_source import Memory, ProcessInfo

MAX_BOOT_STAT_BYTES = 1024 * 1024
MAX_PID_STAT_BYTES = 16 * 1024
MAX_SMAPS_ROLLUP_BYTES = 64 * 1024
MAX_CHILDREN_BYTES = 256 * 1024
MAX_TASKS = 65_536
MAX_CHILDREN = 65_536

_READ_CHUNK_BYTES = 16 * 1024
_OPEN_FLAGS = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
_OPEN_DIR_FLAGS = _OPEN_FLAGS | getattr(os, 'O_DIRECTORY', 0)
_OPEN_FILE_FLAGS = _OPEN_FLAGS | getattr(os, 'O_NONBLOCK', 0)
_SUPPORTS_DIR_FD = os.open in os.supports_dir_fd
_SUPPORTS_SCANDIR_FD = os.scandir in os.supports_fd
_SUPPORTS_LSTAT_DIR_FD = os.lstat in os.supports_dir_fd

_SMAPS_FIELDS: dict[str, str] = {
    'Rss': 'rss_bytes',
    'Pss': 'pss_bytes',
    'SwapPss': 'swap_pss_bytes',
}

# Linux procfs uses 'kB' for 1024-byte kibibytes (proc(5)); support standard
# binary byte units with uppercase 'B' and reject ambiguous or unknown units.
_UNIT_MULTIPLIERS: dict[str, int] = {
    'B': 1,
    'kB': 1024,
    'KB': 1024,
    'KiB': 1024,
    'mB': 1024 ** 2,
    'MB': 1024 ** 2,
    'MiB': 1024 ** 2,
    'gB': 1024 ** 3,
    'GB': 1024 ** 3,
    'GiB': 1024 ** 3,
    'tB': 1024 ** 4,
    'TB': 1024 ** 4,
    'TiB': 1024 ** 4,
}

__all__ = [
    'LinuxSource',
    'MAX_BOOT_STAT_BYTES',
    'MAX_CHILDREN',
    'MAX_CHILDREN_BYTES',
    'MAX_PID_STAT_BYTES',
    'MAX_SMAPS_ROLLUP_BYTES',
    'MAX_TASKS',
]


class LinuxSource:
    """Read-only Linux ``/proc`` implementation of ``ProcessSource``."""

    platform: str = 'linux'

    def __init__(
        self,
        proc_root: str | os.PathLike[str] = '/proc',
        *,
        uid: int | None = None,
        clock_ticks: int | None = None,
        boot_time: int | float | None = None,
    ) -> None:
        raw_root = os.fspath(proc_root)
        if not isinstance(raw_root, str) or not raw_root:
            raise ValueError('invalid_proc_root')
        self._proc_root = Path(raw_root)

        if uid is not None:
            if isinstance(uid, bool) or not isinstance(uid, int) or uid < 0:
                raise ValueError('invalid_uid')
            self._uid: int | None = uid
        elif hasattr(os, 'geteuid'):
            self._uid = os.geteuid()
        else:
            self._uid = None

        if clock_ticks is not None:
            if isinstance(clock_ticks, bool) or not isinstance(clock_ticks, int) or clock_ticks <= 0:
                raise ValueError('invalid_clock_ticks')
            self._clock_ticks: int | None = clock_ticks
        else:
            self._clock_ticks = None

        if boot_time is not None:
            if (
                isinstance(boot_time, bool)
                or not isinstance(boot_time, (int, float))
                or not math.isfinite(boot_time)
                or boot_time < 0
            ):
                raise ValueError('invalid_boot_time')
            self._boot_time: float | None = float(boot_time)
        else:
            self._boot_time = None

    def info(self, pid: int) -> ProcessInfo:
        pid = _validate_pid(pid)
        expected_uid = self._require_uid()
        pid_path = self._proc_root / str(pid)
        pid_fd, _ = _open_dir(pid_path, dir_fd=None, expected_uid=expected_uid)
        try:
            stat_fd = _open_file(
                'stat' if _SUPPORTS_DIR_FD else (pid_path / 'stat'),
                dir_fd=pid_fd if _SUPPORTS_DIR_FD else None,
                expected_uid=expected_uid,
            )
            try:
                raw = _read_fd_bounded(stat_fd, MAX_PID_STAT_BYTES, 'proc_stat_too_large')
            finally:
                os.close(stat_fd)
        finally:
            os.close(pid_fd)

        ppid, start, name = _parse_pid_stat(raw, pid)
        ticks = self._resolve_clock_ticks()
        boot_time = self._resolve_boot_time()
        started_at = boot_time + (start / ticks)
        return ProcessInfo(
            pid=pid,
            ppid=ppid,
            start=start,
            started_at=started_at,
            name=name,
        )

    def children(self, pid: int) -> list[int]:
        pid = _validate_pid(pid)
        expected_uid = self._require_uid()
        pid_path = self._proc_root / str(pid)
        pid_fd, _ = _open_dir(pid_path, dir_fd=None, expected_uid=expected_uid)
        try:
            task_path = pid_path / 'task'
            task_fd, task_st = _open_dir(
                'task' if _SUPPORTS_DIR_FD else task_path,
                dir_fd=pid_fd if _SUPPORTS_DIR_FD else None,
                expected_uid=expected_uid,
            )
            try:
                return _read_task_children(
                    pid,
                    task_fd=task_fd,
                    task_st=task_st,
                    task_path=task_path,
                    expected_uid=expected_uid,
                )
            finally:
                os.close(task_fd)
        finally:
            os.close(pid_fd)

    def memory(self, pid: int) -> Memory:
        pid = _validate_pid(pid)
        expected_uid = self._require_uid()
        pid_path = self._proc_root / str(pid)
        pid_fd, _ = _open_dir(pid_path, dir_fd=None, expected_uid=expected_uid)
        try:
            rollup_fd = _open_file(
                'smaps_rollup' if _SUPPORTS_DIR_FD else (pid_path / 'smaps_rollup'),
                dir_fd=pid_fd if _SUPPORTS_DIR_FD else None,
                expected_uid=expected_uid,
            )
            try:
                raw = _read_fd_bounded(rollup_fd, MAX_SMAPS_ROLLUP_BYTES, 'smaps_rollup_too_large')
            finally:
                os.close(rollup_fd)
        finally:
            os.close(pid_fd)

        return _parse_smaps_rollup(raw)

    def _require_uid(self) -> int:
        if self._uid is None:
            raise ValueError('uid_unavailable')
        return self._uid

    def _resolve_clock_ticks(self) -> int:
        if self._clock_ticks is not None:
            return self._clock_ticks
        sysconf = getattr(os, 'sysconf', None)
        if sysconf is None:
            raise ValueError('clock_ticks_unavailable')
        try:
            ticks = sysconf('SC_CLK_TCK')
        except (OSError, ValueError) as exc:
            raise ValueError('clock_ticks_unavailable') from exc
        if isinstance(ticks, bool) or not isinstance(ticks, int) or ticks <= 0:
            raise ValueError('invalid_clock_ticks')
        self._clock_ticks = ticks
        return ticks

    def _resolve_boot_time(self) -> float:
        if self._boot_time is not None:
            return self._boot_time
        boot_time = _read_boot_time(self._proc_root)
        self._boot_time = boot_time
        return boot_time


def _validate_pid(pid: object) -> int:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError('invalid_pid')
    return pid


def _open_dir(
    path: str | Path,
    *,
    dir_fd: int | None,
    expected_uid: int | None,
) -> tuple[int, os.stat_result]:
    if dir_fd is not None and _SUPPORTS_DIR_FD:
        fd = os.open(path, _OPEN_DIR_FLAGS, dir_fd=dir_fd)
    else:
        if not hasattr(os, 'O_NOFOLLOW'):
            st_link = os.lstat(path)
            if stat.S_ISLNK(st_link.st_mode):
                raise OSError(errno.ELOOP, 'symlink_not_allowed')
        fd = os.open(path, _OPEN_DIR_FLAGS)
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, 'proc_not_directory')
        if expected_uid is not None and st.st_uid != expected_uid:
            raise PermissionError(errno.EACCES, 'process_owner_mismatch')
        return fd, st
    except BaseException:
        os.close(fd)
        raise


def _open_file(
    path: str | Path,
    *,
    dir_fd: int | None,
    expected_uid: int | None,
) -> int:
    if dir_fd is not None and _SUPPORTS_DIR_FD:
        fd = os.open(path, _OPEN_FILE_FLAGS, dir_fd=dir_fd)
    else:
        if not hasattr(os, 'O_NOFOLLOW'):
            st_link = os.lstat(path)
            if stat.S_ISLNK(st_link.st_mode):
                raise OSError(errno.ELOOP, 'symlink_not_allowed')
        fd = os.open(path, _OPEN_FILE_FLAGS)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('proc_file_not_regular')
        if expected_uid is not None and st.st_uid != expected_uid:
            raise PermissionError(errno.EACCES, 'process_owner_mismatch')
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_fd_bounded(fd: int, max_bytes: int, too_large_code: str) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = max_bytes - total
        chunk = os.read(fd, min(_READ_CHUNK_BYTES, remaining + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(too_large_code)
        chunks.append(chunk)
    if not chunks:
        return b''
    return chunks[0] if len(chunks) == 1 else b''.join(chunks)


def _read_boot_time(proc_root: Path) -> float:
    fd = _open_file(proc_root / 'stat', dir_fd=None, expected_uid=None)
    try:
        total = 0
        pending = bytearray()
        while True:
            remaining = MAX_BOOT_STAT_BYTES - total
            chunk = os.read(fd, min(_READ_CHUNK_BYTES, remaining + 1))
            if not chunk:
                break
            if b'\x00' in chunk:
                raise ValueError('invalid_proc_boot_stat')
            total += len(chunk)
            if total > MAX_BOOT_STAT_BYTES:
                raise ValueError('proc_boot_stat_too_large')
            pending.extend(chunk)
            start = 0
            while True:
                nl = pending.find(b'\n', start)
                if nl < 0:
                    break
                btime = _parse_btime_line(pending[start:nl])
                if btime is not None:
                    return btime
                start = nl + 1
            if start:
                del pending[:start]
        if pending:
            btime = _parse_btime_line(pending)
            if btime is not None:
                return btime
    finally:
        os.close(fd)
    raise ValueError('btime_missing')


def _parse_btime_line(line: bytes | bytearray) -> float | None:
    parts = line.split()
    if not parts or parts[0] != b'btime':
        return None
    if len(parts) != 2:
        raise ValueError('invalid_btime')
    return float(_parse_nonneg_ascii_int(parts[1], 'invalid_btime'))


def _parse_pid_stat(raw: bytes, expected_pid: int) -> tuple[int, int, str]:
    if b'\x00' in raw:
        raise ValueError('invalid_proc_stat')
    line = raw.rstrip(b'\r\n')
    if not line:
        raise ValueError('invalid_proc_stat')
    open_idx = line.find(b' (')
    close_idx = line.rfind(b') ')
    if open_idx <= 0 or close_idx < open_idx + 2:
        raise ValueError('invalid_proc_stat')

    stat_pid = _parse_nonneg_ascii_int(line[:open_idx], 'invalid_proc_stat')
    if stat_pid != expected_pid:
        raise ValueError('proc_stat_pid_mismatch')

    comm_bytes = line[open_idx + 2 : close_idx]
    rest = line[close_idx + 2 :]
    if b'\n' in rest or b'\r' in rest:
        raise ValueError('invalid_proc_stat')

    fields = rest.split()
    if len(fields) < 20:
        raise ValueError('invalid_proc_stat')
    state = fields[0]
    if len(state) != 1 or not state.isascii() or not state.isalpha():
        raise ValueError('invalid_proc_stat')
    if state in (b'Z', b'X', b'x'):
        raise ProcessLookupError(errno.ESRCH, 'process_exited')

    ppid = _parse_nonneg_ascii_int(fields[1], 'invalid_proc_stat')
    for field in fields[2:19]:
        _parse_signed_ascii_int(field, 'invalid_proc_stat')
    start = _parse_nonneg_ascii_int(fields[19], 'invalid_proc_stat')
    name = comm_bytes.decode('utf-8', errors='replace')
    return ppid, start, name


def _iter_task_entries(
    task_fd: int,
    task_st: os.stat_result,
    task_path: Path,
):
    if _SUPPORTS_SCANDIR_FD:
        return os.scandir(task_fd)
    path_st = os.lstat(task_path)
    if not os.path.samestat(task_st, path_st):
        raise OSError(errno.ESTALE, 'proc_task_changed')
    return os.scandir(task_path)


def _entry_exists(name: str, *, task_fd: int, full_path: Path) -> bool:
    try:
        if _SUPPORTS_DIR_FD and _SUPPORTS_LSTAT_DIR_FD:
            os.lstat(name, dir_fd=task_fd)
        else:
            os.lstat(full_path)
    except (FileNotFoundError, ProcessLookupError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def _read_task_children(
    pid: int,
    *,
    task_fd: int,
    task_st: os.stat_result,
    task_path: Path,
    expected_uid: int,
) -> list[int]:
    children: set[int] = set()
    entry_count = 0
    task_count = 0
    readable_tasks = 0

    with _iter_task_entries(task_fd, task_st, task_path) as entries:
        for entry in entries:
            entry_count += 1
            if entry_count > MAX_TASKS:
                raise ValueError('task_limit_exceeded')
            name = entry.name
            if not (name.isascii() and name.isdigit()):
                continue
            tid = int(name)
            if tid <= 0:
                continue
            task_count += 1
            tid_path = task_path / name
            try:
                tid_fd, _ = _open_dir(
                    name if _SUPPORTS_DIR_FD else tid_path,
                    dir_fd=task_fd if _SUPPORTS_DIR_FD else None,
                    expected_uid=expected_uid,
                )
            except (FileNotFoundError, ProcessLookupError):
                if tid == pid:
                    raise
                continue
            try:
                try:
                    children_fd = _open_file(
                        'children' if _SUPPORTS_DIR_FD else (tid_path / 'children'),
                        dir_fd=tid_fd if _SUPPORTS_DIR_FD else None,
                        expected_uid=expected_uid,
                    )
                except ProcessLookupError:
                    if tid == pid:
                        raise
                    continue
                except FileNotFoundError:
                    if tid == pid or _entry_exists(name, task_fd=task_fd, full_path=tid_path):
                        raise
                    continue
                try:
                    raw = _read_fd_bounded(children_fd, MAX_CHILDREN_BYTES, 'proc_children_too_large')
                except ProcessLookupError:
                    if tid == pid:
                        raise
                    continue
                except FileNotFoundError:
                    if tid == pid or _entry_exists(name, task_fd=task_fd, full_path=tid_path):
                        raise
                    continue
                finally:
                    os.close(children_fd)
            finally:
                os.close(tid_fd)

            readable_tasks += 1
            for child_pid in _parse_children_bytes(raw):
                if child_pid == pid:
                    continue
                children.add(child_pid)
                if len(children) > MAX_CHILDREN:
                    raise ValueError('children_limit_exceeded')

    if task_count == 0:
        raise ValueError('no_tasks_found')
    if readable_tasks == 0:
        raise FileNotFoundError(errno.ENOENT, 'task_children_unavailable')
    return sorted(children)


def _parse_children_bytes(raw: bytes) -> list[int]:
    if b'\x00' in raw:
        raise ValueError('invalid_proc_children')
    result: list[int] = []
    for token in raw.split():
        child_pid = _parse_nonneg_ascii_int(token, 'invalid_child_pid')
        if child_pid <= 0:
            raise ValueError('invalid_child_pid')
        result.append(child_pid)
    return result


def _parse_smaps_rollup(raw: bytes) -> Memory:
    if b'\x00' in raw:
        raise ValueError('invalid_smaps_rollup')
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        raise ValueError('invalid_smaps_rollup') from None

    values: dict[str, int] = {}
    for raw_line in text.split('\n'):
        line = raw_line.rstrip('\r')
        key, sep, rest = line.partition(':')
        if not sep:
            continue
        field = _SMAPS_FIELDS.get(key.strip())
        if field is None:
            continue
        if field in values:
            raise ValueError('duplicate_smaps_rollup_field')
        values[field] = _parse_size_bytes(rest)

    if not values:
        raise ValueError('smaps_rollup_unavailable')
    return Memory(
        rss_bytes=values.get('rss_bytes'),
        pss_bytes=values.get('pss_bytes'),
        swap_pss_bytes=values.get('swap_pss_bytes'),
        footprint_bytes=None,
    )


def _parse_size_bytes(raw_value: str) -> int:
    parts = raw_value.split()
    if len(parts) != 2:
        raise ValueError('invalid_smaps_rollup_value')
    amount = _parse_nonneg_ascii_int(parts[0], 'invalid_smaps_rollup_value')
    multiplier = _UNIT_MULTIPLIERS.get(parts[1])
    if multiplier is None:
        raise ValueError('unknown_smaps_rollup_unit')
    return amount * multiplier


def _parse_nonneg_ascii_int(token: bytes | bytearray | str, error_code: str) -> int:
    if not token or not token.isascii() or not token.isdigit():
        raise ValueError(error_code)
    return int(token)


def _parse_signed_ascii_int(token: bytes, error_code: str) -> int:
    if not token:
        raise ValueError(error_code)
    digits = token[1:] if token[0:1] == b'-' else token
    if not digits or not digits.isascii() or not digits.isdigit():
        raise ValueError(error_code)
    return int(token)
