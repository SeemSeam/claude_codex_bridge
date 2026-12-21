"""Native macOS ``ProcessSource`` backed by ``libproc``.

ABI constants and struct layouts match Apple XNU public headers:
``<sys/param.h>``, ``<sys/proc.h>``, ``<sys/proc_info.h>``, ``<sys/resource.h>``,
and ``<libproc.h>``.

Only current-user processes are inspected, using targeted per-PID calls
(``proc_pidinfo`` with ``PROC_PIDTBSDINFO``, ``proc_pid_rusage`` with
``RUSAGE_INFO_V2``, and ``proc_listchildpids``). Command lines, executable paths,
environment variables, and system-wide process scans are never used.

This module is safe to import on non-Darwin platforms; native library loading
occurs only when instantiating ``MacOSSource()`` without an injected ``libproc``.
"""

from __future__ import annotations

import ctypes
import errno
import os
import sys
from typing import Any

from .process_source import Memory, ProcessInfo

# Verified against Apple XNU headers (bsd/sys/param.h, proc.h, proc_info.h, resource.h).
MAXCOMLEN = 16
PROC_PIDTBSDINFO = 3
PROC_PPID_ONLY = 6
RUSAGE_INFO_V2 = 2
SZOMB = 5

PROC_BSDINFO_SIZE = 136
RUSAGE_INFO_V2_SIZE = 160

_USEC_PER_SEC = 1_000_000
_INT32_MAX = (1 << 31) - 1
_UINT32_MAX = (1 << 32) - 1
_INITIAL_CHILD_CAPACITY = 64
_MAX_CHILD_CAPACITY = 65_536
_ENOTSUP = getattr(errno, 'ENOTSUP', getattr(errno, 'EOPNOTSUPP', errno.ENOSYS))
_LIBPROC_PATHS = (
    '/usr/lib/libproc.dylib',
    '/usr/lib/libSystem.B.dylib',
)
_REQUIRED_SYMBOLS = (
    'proc_pidinfo',
    'proc_pid_rusage',
    'proc_listchildpids',
)


class ProcBsdInfo(ctypes.Structure):
    """Exact ABI layout of Apple XNU ``struct proc_bsdinfo`` (136 bytes)."""

    _fields_ = [
        ('pbi_flags', ctypes.c_uint32),
        ('pbi_status', ctypes.c_uint32),
        ('pbi_xstatus', ctypes.c_uint32),
        ('pbi_pid', ctypes.c_uint32),
        ('pbi_ppid', ctypes.c_uint32),
        ('pbi_uid', ctypes.c_uint32),
        ('pbi_gid', ctypes.c_uint32),
        ('pbi_ruid', ctypes.c_uint32),
        ('pbi_rgid', ctypes.c_uint32),
        ('pbi_svuid', ctypes.c_uint32),
        ('pbi_svgid', ctypes.c_uint32),
        ('rfu_1', ctypes.c_uint32),
        ('pbi_comm', ctypes.c_char * MAXCOMLEN),
        ('pbi_name', ctypes.c_char * (2 * MAXCOMLEN)),
        ('pbi_nfiles', ctypes.c_uint32),
        ('pbi_pgid', ctypes.c_uint32),
        ('pbi_pjobc', ctypes.c_uint32),
        ('e_tdev', ctypes.c_uint32),
        ('e_tpgid', ctypes.c_uint32),
        ('pbi_nice', ctypes.c_int32),
        ('pbi_start_tvsec', ctypes.c_uint64),
        ('pbi_start_tvusec', ctypes.c_uint64),
    ]


class RusageInfoV2(ctypes.Structure):
    """Exact ABI layout of Apple XNU ``struct rusage_info_v2`` (160 bytes)."""

    _fields_ = [
        ('ri_uuid', ctypes.c_uint8 * 16),
        ('ri_user_time', ctypes.c_uint64),
        ('ri_system_time', ctypes.c_uint64),
        ('ri_pkg_idle_wkups', ctypes.c_uint64),
        ('ri_interrupt_wkups', ctypes.c_uint64),
        ('ri_pageins', ctypes.c_uint64),
        ('ri_wired_size', ctypes.c_uint64),
        ('ri_resident_size', ctypes.c_uint64),
        ('ri_phys_footprint', ctypes.c_uint64),
        ('ri_proc_start_abstime', ctypes.c_uint64),
        ('ri_proc_exit_abstime', ctypes.c_uint64),
        ('ri_child_user_time', ctypes.c_uint64),
        ('ri_child_system_time', ctypes.c_uint64),
        ('ri_child_pkg_idle_wkups', ctypes.c_uint64),
        ('ri_child_interrupt_wkups', ctypes.c_uint64),
        ('ri_child_pageins', ctypes.c_uint64),
        ('ri_child_elapsed_abstime', ctypes.c_uint64),
        ('ri_diskio_bytesread', ctypes.c_uint64),
        ('ri_diskio_byteswritten', ctypes.c_uint64),
    ]


def _errno_error(err: int, fallback: str) -> OSError:
    if err > 0:
        try:
            message = os.strerror(err)
        except ValueError:
            message = fallback
        return OSError(err, message)
    return OSError(errno.EIO, fallback)


def _validate_pid(pid: int) -> int:
    if isinstance(pid, bool) or not isinstance(pid, int):
        raise ValueError(f'pid must be an int, got {type(pid).__name__}')
    if pid <= 0 or pid > _INT32_MAX:
        raise ValueError(f'pid out of valid range: {pid}')
    return pid


def _resolve_uid(uid: int | None) -> int:
    if uid is None:
        geteuid = getattr(os, 'geteuid', None)
        if geteuid is None:
            raise OSError(_ENOTSUP, 'cannot determine effective user id on this platform')
        return int(geteuid())
    if isinstance(uid, bool) or not isinstance(uid, int):
        raise ValueError(f'uid must be an int, got {type(uid).__name__}')
    if uid < 0 or uid > _UINT32_MAX:
        raise ValueError(f'uid out of valid range: {uid}')
    return uid


def _validate_libproc(libproc: Any) -> Any:
    for name in _REQUIRED_SYMBOLS:
        fn = getattr(libproc, name, None)
        if not callable(fn):
            raise OSError(errno.ENOSYS, f'libproc missing required function {name}')
    return libproc


def _configure_native_libproc(lib: ctypes.CDLL) -> ctypes.CDLL:
    pidinfo = lib.proc_pidinfo
    pidinfo.argtypes = (
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    )
    pidinfo.restype = ctypes.c_int

    pid_rusage = lib.proc_pid_rusage
    pid_rusage.argtypes = (
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
    )
    pid_rusage.restype = ctypes.c_int

    listchildpids = lib.proc_listchildpids
    listchildpids.argtypes = (
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.c_int,
    )
    listchildpids.restype = ctypes.c_int
    return lib


def _load_libproc() -> ctypes.CDLL:
    if sys.platform != 'darwin':
        raise OSError(_ENOTSUP, 'MacOSSource requires macOS')
    last_error: OSError | None = None
    for path in _LIBPROC_PATHS:
        try:
            lib = ctypes.CDLL(path, use_errno=True)
            return _configure_native_libproc(lib)
        except AttributeError as exc:
            last_error = OSError(errno.ENOSYS, f'libproc missing required symbol: {exc}')
        except OSError as exc:
            last_error = exc
    assert last_error is not None
    raise last_error


class MacOSSource:
    """Native macOS ``ProcessSource`` for current-user processes."""

    platform: str = 'macos'

    def __init__(
        self,
        *,
        libproc: Any | None = None,
        uid: int | None = None,
    ) -> None:
        self._uid = _resolve_uid(uid)
        self._libproc = _load_libproc() if libproc is None else _validate_libproc(libproc)

    def _read_bsdinfo(self, pid: int) -> ProcBsdInfo:
        bsd = ProcBsdInfo()
        expected_size = ctypes.sizeof(bsd)
        ctypes.set_errno(0)
        size = int(
            self._libproc.proc_pidinfo(
                pid,
                PROC_PIDTBSDINFO,
                0,
                ctypes.byref(bsd),
                expected_size,
            )
        )
        err = ctypes.get_errno()
        if size <= 0:
            raise _errno_error(err, 'proc_pidinfo returned no data')
        if size != expected_size:
            raise ValueError(f'proc_bsdinfo size mismatch: expected {expected_size}, got {size}')
        if int(bsd.pbi_pid) != pid:
            raise ValueError(f'proc_bsdinfo pid mismatch: expected {pid}, got {int(bsd.pbi_pid)}')
        if int(bsd.pbi_uid) != self._uid:
            raise PermissionError(errno.EPERM, 'process belongs to another user')
        if int(bsd.pbi_status) == SZOMB:
            raise ProcessLookupError(errno.ESRCH, 'process is a zombie')
        return bsd

    def info(self, pid: int) -> ProcessInfo:
        pid = _validate_pid(pid)
        bsd = self._read_bsdinfo(pid)
        ppid = int(bsd.pbi_ppid)
        if ppid > _INT32_MAX:
            raise ValueError(f'proc_bsdinfo ppid out of valid range: {ppid}')
        tv_sec = int(bsd.pbi_start_tvsec)
        tv_usec = int(bsd.pbi_start_tvusec)
        if tv_usec >= _USEC_PER_SEC:
            raise ValueError(f'proc_bsdinfo start microseconds out of range: {tv_usec}')
        start = tv_sec * _USEC_PER_SEC + tv_usec
        if start <= 0:
            raise ValueError('proc_bsdinfo missing process start time')
        started_at = start / _USEC_PER_SEC
        raw_name = bsd.pbi_name if bsd.pbi_name else bsd.pbi_comm
        name = raw_name.decode('utf-8', errors='replace')
        return ProcessInfo(
            pid=pid,
            ppid=ppid,
            start=start,
            started_at=started_at,
            name=name,
        )

    def children(self, pid: int) -> list[int]:
        pid = _validate_pid(pid)
        self._read_bsdinfo(pid)
        capacity = _INITIAL_CHILD_CAPACITY
        while True:
            buf = (ctypes.c_int * capacity)()
            buf_bytes = ctypes.sizeof(buf)
            # Apple XNU libproc.c returns 0 (not -1) when __proc_info fails,
            # leaving errno set; clear errno first so an empty child list
            # (count == 0, errno == 0) is distinguishable from a syscall error.
            ctypes.set_errno(0)
            count = int(self._libproc.proc_listchildpids(pid, ctypes.byref(buf), buf_bytes))
            err = ctypes.get_errno()
            if count < 0:
                raise _errno_error(err, f'proc_listchildpids failed with status {count}')
            if count == 0:
                if err != 0:
                    raise _errno_error(err, 'proc_listchildpids failed')
                return []
            if count > capacity:
                raise ValueError(
                    f'proc_listchildpids returned count {count} exceeding capacity {capacity}'
                )
            if count < capacity:
                break
            if capacity >= _MAX_CHILD_CAPACITY:
                raise OSError(errno.ENOMEM, 'proc_listchildpids exceeded maximum child buffer capacity')
            capacity = min(capacity * 2, _MAX_CHILD_CAPACITY)

        result: list[int] = []
        seen: set[int] = set()
        for idx in range(count):
            child_pid = int(buf[idx])
            if child_pid <= 0 or child_pid == pid or child_pid in seen:
                continue
            seen.add(child_pid)
            result.append(child_pid)
        return result

    def memory(self, pid: int) -> Memory:
        pid = _validate_pid(pid)
        self._read_bsdinfo(pid)
        usage = RusageInfoV2()
        ctypes.set_errno(0)
        rc = int(
            self._libproc.proc_pid_rusage(
                pid,
                RUSAGE_INFO_V2,
                ctypes.byref(usage),
            )
        )
        if rc != 0:
            raise _errno_error(ctypes.get_errno(), f'proc_pid_rusage failed with status {rc}')
        return Memory(
            rss_bytes=int(usage.ri_resident_size),
            pss_bytes=None,
            swap_pss_bytes=None,
            footprint_bytes=int(usage.ri_phys_footprint),
        )


__all__ = [
    'MAXCOMLEN',
    'PROC_BSDINFO_SIZE',
    'PROC_PIDTBSDINFO',
    'PROC_PPID_ONLY',
    'RUSAGE_INFO_V2',
    'RUSAGE_INFO_V2_SIZE',
    'SZOMB',
    'MacOSSource',
    'ProcBsdInfo',
    'RusageInfoV2',
]
