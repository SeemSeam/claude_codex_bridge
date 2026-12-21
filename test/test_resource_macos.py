from __future__ import annotations

import ctypes
import errno
import os
import struct
import sys
from types import SimpleNamespace

import pytest

from resource_usage import macos
from resource_usage.macos import (
    MAXCOMLEN,
    PROC_BSDINFO_SIZE,
    PROC_PIDTBSDINFO,
    RUSAGE_INFO_V2,
    RUSAGE_INFO_V2_SIZE,
    SZOMB,
    MacOSSource,
    ProcBsdInfo,
    RusageInfoV2,
)
from resource_usage.process_source import Memory, ProcessInfo

_UID = 501


def _pack_bsdinfo(
    *,
    pid: int = 1000,
    ppid: int = 1,
    uid: int = _UID,
    status: int = 2,
    comm: bytes = b'python3',
    name: bytes = b'',
    nice: int = 0,
    start_tvsec: int = 1_700_000_123,
    start_tvusec: int = 456_789,
    flags: int = 0x10,
) -> bytes:
    """Pack raw ``struct proc_bsdinfo`` bytes matching Apple XNU <sys/proc_info.h>."""
    return struct.pack(
        '=12I16s32s5Ii2Q',
        flags,
        status,
        0,  # pbi_xstatus
        pid,
        ppid,
        uid,
        20,  # pbi_gid
        uid,  # pbi_ruid
        20,  # pbi_rgid
        uid,  # pbi_svuid
        20,  # pbi_svgid
        0,  # rfu_1
        comm,
        name,
        16,  # pbi_nfiles
        pid,  # pbi_pgid
        1,  # pbi_pjobc
        0xFFFFFFFF,  # e_tdev (NODEV)
        0,  # e_tpgid
        nice,
        start_tvsec,
        start_tvusec,
    )


def _pack_rusage_v2(
    *,
    resident_size: int = 0,
    phys_footprint: int = 0,
    wired_size: int = 0,
    user_time: int = 100,
    system_time: int = 50,
    diskio_bytesread: int = 4096,
    diskio_byteswritten: int = 8192,
) -> bytes:
    """Pack raw ``struct rusage_info_v2`` bytes matching Apple XNU <sys/resource.h>."""
    return struct.pack(
        '=16s18Q',
        bytes(range(16)),  # ri_uuid
        user_time,
        system_time,
        1,  # ri_pkg_idle_wkups
        2,  # ri_interrupt_wkups
        3,  # ri_pageins
        wired_size,
        resident_size,
        phys_footprint,
        10_000,  # ri_proc_start_abstime
        0,  # ri_proc_exit_abstime
        0,  # ri_child_user_time
        0,  # ri_child_system_time
        0,  # ri_child_pkg_idle_wkups
        0,  # ri_child_interrupt_wkups
        0,  # ri_child_pageins
        0,  # ri_child_elapsed_abstime
        diskio_bytesread,
        diskio_byteswritten,
    )


class _FakeLibProc:
    """Raw-byte ABI simulator for Apple XNU libproc entry points."""

    def __init__(self) -> None:
        self.bsd_payloads: dict[int, bytes] = {}
        self.bsd_errors: dict[int, tuple[int, int]] = {}
        self.rusage_payloads: dict[int, bytes] = {}
        self.rusage_errors: dict[int, tuple[int, int]] = {}
        self.children_by_pid: dict[int, list[int]] = {}
        self.children_errors: dict[int, tuple[int, int]] = {}
        self.bsd_calls: list[tuple[int, int, int, int]] = []
        self.rusage_calls: list[tuple[int, int]] = []
        self.child_calls: list[tuple[int, int]] = []

    def proc_pidinfo(self, pid: int, flavor: int, arg: int, buf_ptr: object, buf_size: int) -> int:
        self.bsd_calls.append((pid, flavor, arg, buf_size))
        if flavor != PROC_PIDTBSDINFO or arg != 0:
            ctypes.set_errno(errno.EINVAL)
            return 0
        if pid in self.bsd_errors:
            retval, err = self.bsd_errors[pid]
            if err:
                ctypes.set_errno(err)
            return retval
        payload = self.bsd_payloads.get(pid)
        if payload is None:
            ctypes.set_errno(errno.ESRCH)
            return 0
        if buf_size < len(payload):
            ctypes.set_errno(errno.ENOMEM)
            return 0
        ctypes.memmove(buf_ptr, payload, len(payload))
        return len(payload)

    def proc_pid_rusage(self, pid: int, flavor: int, buf_ptr: object) -> int:
        self.rusage_calls.append((pid, flavor))
        if flavor != RUSAGE_INFO_V2:
            ctypes.set_errno(errno.EINVAL)
            return -1
        if pid in self.rusage_errors:
            retval, err = self.rusage_errors[pid]
            if err:
                ctypes.set_errno(err)
            return retval
        payload = self.rusage_payloads.get(pid)
        if payload is None:
            ctypes.set_errno(errno.ESRCH)
            return -1
        ctypes.memmove(buf_ptr, payload, len(payload))
        return 0

    def proc_listchildpids(self, ppid: int, buf_ptr: object, buf_bytes: int) -> int:
        self.child_calls.append((ppid, buf_bytes))
        if ppid in self.children_errors:
            retval, err = self.children_errors[ppid]
            if err:
                ctypes.set_errno(err)
            return retval
        int_size = ctypes.sizeof(ctypes.c_int)
        if buf_bytes < int_size:
            ctypes.set_errno(errno.ENOMEM)
            return 0
        capacity = buf_bytes // int_size
        kids = self.children_by_pid.get(ppid, [])
        written = kids[:capacity]
        if written:
            raw = struct.pack(f'={len(written)}i', *written)
            ctypes.memmove(buf_ptr, raw, len(raw))
        return len(written)


def test_abi_struct_sizes_offsets_and_constants() -> None:
    assert MAXCOMLEN == 16
    assert PROC_PIDTBSDINFO == 3
    assert RUSAGE_INFO_V2 == 2
    assert SZOMB == 5

    assert ctypes.sizeof(ProcBsdInfo) == PROC_BSDINFO_SIZE == 136
    assert ProcBsdInfo.pbi_pid.offset == 12
    assert ProcBsdInfo.pbi_ppid.offset == 16
    assert ProcBsdInfo.pbi_uid.offset == 20
    assert ProcBsdInfo.pbi_comm.offset == 48
    assert ProcBsdInfo.pbi_name.offset == 64
    assert ProcBsdInfo.pbi_nice.offset == 116
    assert ProcBsdInfo.pbi_start_tvsec.offset == 120
    assert ProcBsdInfo.pbi_start_tvusec.offset == 128

    assert ctypes.sizeof(RusageInfoV2) == RUSAGE_INFO_V2_SIZE == 160
    assert RusageInfoV2.ri_wired_size.offset == 56
    assert RusageInfoV2.ri_resident_size.offset == 64
    assert RusageInfoV2.ri_phys_footprint.offset == 72
    assert RusageInfoV2.ri_diskio_byteswritten.offset == 152


def test_info_maps_raw_bsdinfo_birth_precision_and_name_precedence() -> None:
    lib = _FakeLibProc()
    lib.bsd_payloads[42] = _pack_bsdinfo(
        pid=42,
        ppid=7,
        comm=b'short-comm',
        name=b'ccb-mobile-host-extended\x00SECRET',
        start_tvsec=1_700_000_555,
        start_tvusec=123_456,
    )
    lib.bsd_payloads[43] = _pack_bsdinfo(
        pid=43,
        ppid=42,
        comm=b'python3.12\x00NOISE',
        name=b'',
        start_tvsec=1_700_000_555,
        start_tvusec=123_457,
    )
    lib.bsd_payloads[44] = _pack_bsdinfo(
        pid=44,
        ppid=42,
        comm=b'fallback',
        name=(b'a' * 30) + b'\xff\xfe',  # full 32 bytes without NUL and invalid UTF-8
        start_tvsec=1_700_000_556,
        start_tvusec=0,
    )

    source = MacOSSource(libproc=lib, uid=_UID)
    assert source.platform == 'macos'

    first = source.info(42)
    second = source.info(43)
    third = source.info(44)

    assert first == ProcessInfo(
        pid=42,
        ppid=7,
        start=1_700_000_555_123_456,
        started_at=1_700_000_555.123456,
        name='ccb-mobile-host-extended',
    )
    assert second == ProcessInfo(
        pid=43,
        ppid=42,
        start=1_700_000_555_123_457,
        started_at=1_700_000_555.123457,
        name='python3.12',
    )
    assert first.start < second.start
    assert third.name == ('a' * 30) + '\ufffd\ufffd'
    assert lib.bsd_calls[0] == (42, PROC_PIDTBSDINFO, 0, PROC_BSDINFO_SIZE)


def test_memory_maps_phys_footprint_and_resident_never_synthesizes_pss() -> None:
    lib = _FakeLibProc()
    large_footprint = (5 << 30) + 12_345  # > 4 GiB verifies uint64_t decoding
    large_rss = (6 << 30) + 67_890
    lib.bsd_payloads[100] = _pack_bsdinfo(pid=100)
    lib.rusage_payloads[100] = _pack_rusage_v2(
        resident_size=large_rss,
        phys_footprint=large_footprint,
        wired_size=999_999,
    )
    lib.bsd_payloads[101] = _pack_bsdinfo(pid=101)
    lib.rusage_payloads[101] = _pack_rusage_v2(
        resident_size=0,
        phys_footprint=0,
    )

    source = MacOSSource(libproc=lib, uid=_UID)

    assert source.memory(100) == Memory(
        rss_bytes=large_rss,
        pss_bytes=None,
        swap_pss_bytes=None,
        footprint_bytes=large_footprint,
    )
    assert source.memory(101) == Memory(
        rss_bytes=0,
        pss_bytes=None,
        swap_pss_bytes=None,
        footprint_bytes=0,
    )
    assert lib.rusage_calls == [(100, RUSAGE_INFO_V2), (101, RUSAGE_INFO_V2)]


def test_children_targeted_growth_dedup_and_apple_zero_return_errno() -> None:
    lib = _FakeLibProc()
    lib.bsd_payloads[200] = _pack_bsdinfo(pid=200)
    lib.children_by_pid[200] = []

    lib.bsd_payloads[201] = _pack_bsdinfo(pid=201)
    # 70 unique children exceed initial 64-entry buffer, forcing resize.
    expected_kids = list(range(3000, 3070))
    lib.children_by_pid[201] = [0, -5, 201, 3000, *expected_kids, 3069]

    source = MacOSSource(libproc=lib, uid=_UID)

    # Stale errno must be cleared before calling proc_listchildpids so empty list succeeds.
    ctypes.set_errno(errno.EPERM)
    try:
        assert source.children(200) == []
    finally:
        ctypes.set_errno(0)

    kids = source.children(201)
    assert kids == expected_kids
    int_size = ctypes.sizeof(ctypes.c_int)
    assert lib.child_calls == [
        (200, 64 * int_size),
        (201, 64 * int_size),
        (201, 128 * int_size),
    ]


def test_children_raises_on_zero_return_with_errno_and_bad_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib = _FakeLibProc()
    for pid in (300, 301, 302, 303, 304):
        lib.bsd_payloads[pid] = _pack_bsdinfo(pid=pid)

    # Apple XNU libproc.c returns 0 with errno set on syscall error.
    lib.children_errors[300] = (0, errno.EPERM)
    lib.children_errors[301] = (0, errno.ENOMEM)
    lib.children_errors[302] = (-1, errno.ESRCH)
    # Corrupt count exceeding buffer capacity (e.g. byte count instead of PID count).
    lib.children_errors[303] = (256, 0)
    # Always saturates buffer up to cap.
    lib.children_by_pid[304] = list(range(4000, 4200))

    source = MacOSSource(libproc=lib, uid=_UID)

    with pytest.raises(PermissionError):
        source.children(300)
    with pytest.raises(OSError) as nomem:
        source.children(301)
    assert nomem.value.errno == errno.ENOMEM
    with pytest.raises(ProcessLookupError):
        source.children(302)
    with pytest.raises(ValueError, match='exceeding capacity'):
        source.children(303)

    monkeypatch.setattr(macos, '_MAX_CHILD_CAPACITY', 128)
    with pytest.raises(OSError) as capped:
        source.children(304)
    assert capped.value.errno == errno.ENOMEM


def test_current_user_only_enforced_across_all_methods() -> None:
    lib = _FakeLibProc()
    # Kernel returned proc_bsdinfo (e.g. caller is root), but process uid differs.
    lib.bsd_payloads[500] = _pack_bsdinfo(pid=500, uid=0)
    lib.rusage_payloads[500] = _pack_rusage_v2(resident_size=4096, phys_footprint=4096)
    lib.children_by_pid[500] = [501]

    source = MacOSSource(libproc=lib, uid=_UID)

    with pytest.raises(PermissionError):
        source.info(500)
    with pytest.raises(PermissionError):
        source.memory(500)
    with pytest.raises(PermissionError):
        source.children(500)

    # Rejecting at proc_bsdinfo prevents touching rusage or child listing for other users.
    assert lib.rusage_calls == []
    assert lib.child_calls == []


@pytest.mark.parametrize('bad_pid', [0, -1, -999, True, False, (1 << 31), '42', 1.5])
def test_invalid_pids_raise_value_error_without_calling_libproc(bad_pid: object) -> None:
    lib = _FakeLibProc()
    source = MacOSSource(libproc=lib, uid=_UID)

    with pytest.raises(ValueError):
        source.info(bad_pid)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        source.memory(bad_pid)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        source.children(bad_pid)  # type: ignore[arg-type]

    assert lib.bsd_calls == []
    assert lib.rusage_calls == []
    assert lib.child_calls == []


def test_bsdinfo_and_rusage_error_and_corruption_mapping() -> None:
    lib = _FakeLibProc()
    lib.bsd_errors[600] = (0, errno.ESRCH)
    lib.bsd_errors[601] = (0, errno.EPERM)
    lib.bsd_errors[602] = (0, 0)
    lib.bsd_errors[603] = (PROC_BSDINFO_SIZE - 8, 0)
    lib.bsd_payloads[604] = _pack_bsdinfo(pid=9999)  # pid mismatch
    lib.bsd_payloads[605] = _pack_bsdinfo(pid=605, status=SZOMB)
    lib.bsd_payloads[606] = _pack_bsdinfo(pid=606, start_tvsec=1_700_000_000, start_tvusec=1_000_000)
    lib.bsd_payloads[607] = _pack_bsdinfo(pid=607, start_tvsec=0, start_tvusec=0)
    lib.bsd_payloads[608] = _pack_bsdinfo(pid=608, ppid=(1 << 31))

    for pid in (610, 611, 612, 613):
        lib.bsd_payloads[pid] = _pack_bsdinfo(pid=pid)
    lib.rusage_errors[610] = (-1, errno.ESRCH)
    lib.rusage_errors[611] = (-1, errno.EACCES)
    lib.rusage_errors[612] = (-1, errno.EINVAL)
    lib.rusage_errors[613] = (-1, 0)

    source = MacOSSource(libproc=lib, uid=_UID)

    with pytest.raises(ProcessLookupError):
        source.info(600)
    with pytest.raises(PermissionError):
        source.info(601)

    # Clear stale errno before proc_pidinfo so a zero-errno failure doesn't inherit EPERM.
    ctypes.set_errno(errno.EPERM)
    try:
        with pytest.raises(OSError) as empty_err:
            source.info(602)
        assert not isinstance(empty_err.value, PermissionError)
        assert empty_err.value.errno == errno.EIO
    finally:
        ctypes.set_errno(0)

    with pytest.raises(ValueError, match='size mismatch'):
        source.info(603)
    with pytest.raises(ValueError, match='pid mismatch'):
        source.info(604)
    with pytest.raises(ProcessLookupError):
        source.info(605)
    with pytest.raises(ValueError, match='microseconds'):
        source.info(606)
    with pytest.raises(ValueError, match='start time'):
        source.info(607)
    with pytest.raises(ValueError, match='ppid'):
        source.info(608)

    with pytest.raises(ProcessLookupError):
        source.memory(610)
    with pytest.raises(PermissionError):
        source.memory(611)
    with pytest.raises(OSError) as einval:
        source.memory(612)
    assert einval.value.errno == errno.EINVAL

    ctypes.set_errno(errno.EPERM)
    try:
        with pytest.raises(OSError) as rusage_zero_errno:
            source.memory(613)
        assert not isinstance(rusage_zero_errno.value, PermissionError)
        assert rusage_zero_errno.value.errno == errno.EIO
    finally:
        ctypes.set_errno(0)


def test_constructor_validates_platform_uid_and_libproc_symbols(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(macos.sys, 'platform', 'linux')
    with pytest.raises(OSError) as unsupported:
        MacOSSource()
    assert unsupported.value.errno == macos._ENOTSUP

    with pytest.raises(OSError) as missing_sym:
        MacOSSource(libproc=SimpleNamespace(proc_pidinfo=lambda *_: 0), uid=_UID)
    assert missing_sym.value.errno == errno.ENOSYS

    lib = _FakeLibProc()
    for bad_uid in (-1, True, (1 << 32), '501'):
        with pytest.raises(ValueError):
            MacOSSource(libproc=lib, uid=bad_uid)  # type: ignore[arg-type]


@pytest.mark.skipif(
    sys.platform != 'darwin',
    reason='native macOS libproc self smoke test requires Darwin',
)
def test_darwin_native_self_smoke() -> None:
    source = MacOSSource()
    assert source.platform == 'macos'

    pid = os.getpid()
    first = source.info(pid)
    second = source.info(pid)
    assert first == second
    assert first.pid == pid
    assert first.ppid == os.getppid()
    assert first.start > 0
    assert first.started_at > 0
    assert isinstance(first.name, str) and first.name

    mem = source.memory(pid)
    assert mem.footprint_bytes is not None and mem.footprint_bytes > 0
    assert mem.rss_bytes is not None and mem.rss_bytes > 0
    assert mem.pss_bytes is None
    assert mem.swap_pss_bytes is None

    kids = source.children(pid)
    assert isinstance(kids, list)
    assert all(isinstance(child, int) and child > 0 and child != pid for child in kids)
