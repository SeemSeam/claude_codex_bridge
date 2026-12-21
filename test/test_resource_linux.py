from __future__ import annotations

import errno
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from resource_usage import linux
from resource_usage.linux import LinuxSource
from resource_usage.process_source import Memory, ProcessInfo

_POSIX_PERMS_ENFORCED = hasattr(os, 'geteuid') and os.geteuid() != 0


def _stat_line(
    pid: int,
    comm: bytes | str,
    *,
    state: bytes = b'S',
    ppid: int = 1,
    start: int = 12_345,
    extra_fields: bytes = b' 987654 123',
    trailing: bytes = b'\n',
) -> bytes:
    comm_bytes = comm.encode('utf-8') if isinstance(comm, str) else comm
    # Fields 3..22: state, ppid, 17 signed/unsigned ints (fields 5..21), starttime.
    middle = b' '.join(
        [
            state,
            str(ppid).encode('ascii'),
            str(pid).encode('ascii'),
            str(pid).encode('ascii'),
            b'0',
            b'-1',
            b'4194304',
            b'120',
            b'0',
            b'2',
            b'0',
            b'15',
            b'7',
            b'0',
            b'0',
            b'20',
            b'-5',
            b'2',
            b'0',
            str(start).encode('ascii'),
        ]
    )
    return str(pid).encode('ascii') + b' (' + comm_bytes + b') ' + middle + extra_fields + trailing


def _write_boot_stat(proc_root: Path, btime: int = 1_700_000_000, *, prefix: bytes = b'') -> Path:
    proc_root.mkdir(parents=True, exist_ok=True)
    path = proc_root / 'stat'
    body = (
        prefix
        + b'cpu  100 20 30 400 5 0 1 0 0 0\n'
        + b'cpu0 50 10 15 200 2 0 1 0 0 0\n'
        + b'intr 1000 '
        + (b'0 ' * 128)
        + b'\n'
        + b'ctxt 9999\n'
        + f'btime {btime}\n'.encode('ascii')
        + b'processes 500\n'
    )
    path.write_bytes(body)
    return path


def _make_pid_dir(
    proc_root: Path,
    pid: int,
    *,
    comm: bytes | str = 'python3',
    ppid: int = 1,
    start: int = 12_345,
    stat_bytes: bytes | None = None,
    smaps_rollup: bytes | str | None = None,
    tasks: dict[int, bytes | str | None] | None = None,
) -> Path:
    pid_dir = proc_root / str(pid)
    pid_dir.mkdir(parents=True, exist_ok=True)
    if stat_bytes is not None:
        (pid_dir / 'stat').write_bytes(stat_bytes)
    else:
        (pid_dir / 'stat').write_bytes(_stat_line(pid, comm, ppid=ppid, start=start))

    if smaps_rollup is not None:
        raw_rollup = smaps_rollup.encode('utf-8') if isinstance(smaps_rollup, str) else smaps_rollup
        (pid_dir / 'smaps_rollup').write_bytes(raw_rollup)

    if tasks is not None:
        task_root = pid_dir / 'task'
        task_root.mkdir(exist_ok=True)
        for tid, children_content in tasks.items():
            tid_dir = task_root / str(tid)
            tid_dir.mkdir(exist_ok=True)
            if children_content is not None:
                raw_children = (
                    children_content.encode('utf-8')
                    if isinstance(children_content, str)
                    else children_content
                )
                (tid_dir / 'children').write_bytes(raw_children)
    return pid_dir


def test_platform_and_constructor_validation(tmp_path: Path) -> None:
    source = LinuxSource(tmp_path)
    assert source.platform == 'linux'
    assert LinuxSource.platform == 'linux'

    with pytest.raises(ValueError):
        LinuxSource('')
    for bad_uid in (-1, True, False):
        with pytest.raises(ValueError):
            LinuxSource(tmp_path, uid=bad_uid)  # type: ignore[arg-type]
    for bad_ticks in (0, -100, True, False):
        with pytest.raises(ValueError):
            LinuxSource(tmp_path, clock_ticks=bad_ticks)  # type: ignore[arg-type]
    for bad_btime in (-1, float('nan'), float('inf'), True, False):
        with pytest.raises(ValueError):
            LinuxSource(tmp_path, boot_time=bad_btime)  # type: ignore[arg-type]


def test_info_uses_btime_and_clock_ticks_accurately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = tmp_path / 'proc'
    _write_boot_stat(proc, btime=1_700_000_000)
    _make_pid_dir(proc, 4242, comm='python3', ppid=100, start=500_125)

    monkeypatch.setattr(os, 'sysconf', lambda name: 250 if name == 'SC_CLK_TCK' else -1, raising=False)
    source = LinuxSource(proc)
    info = source.info(4242)

    assert info == ProcessInfo(
        pid=4242,
        ppid=100,
        start=500_125,
        started_at=1_700_000_000.0 + (500_125 / 250),
        name='python3',
    )
    assert isinstance(info.start, int)
    assert isinstance(info.started_at, float)

    # Boot time and clock ticks stay pinned for the instance so identity re-checks remain stable.
    _write_boot_stat(proc, btime=1_700_000_001)
    assert source.info(4242) == info

    # Explicit clock_ticks override and boot_time=0 (falsy boundary) both work.
    explicit = LinuxSource(proc, clock_ticks=1000, boot_time=0)
    info_zero = explicit.info(4242)
    assert info_zero.started_at == pytest.approx(500.125)


def test_info_reads_btime_across_chunk_boundary_and_without_trailing_newline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = tmp_path / 'proc'
    # Force a long intr line that spans multiple read chunks and put btime at EOF with no '\n'.
    monkeypatch.setattr(linux, '_READ_CHUNK_BYTES', 32)
    proc.mkdir()
    (proc / 'stat').write_bytes(
        b'cpu 1 2 3 4\n'
        + b'intr ' + (b'0 ' * 80) + b'\n'
        + b'btime_ignored 999\n'
        + b'btime 1712345678'
    )
    _make_pid_dir(proc, 77, comm='ccb', ppid=1, start=250)

    source = LinuxSource(proc, clock_ticks=100)
    info = source.info(77)
    assert info.started_at == pytest.approx(1_712_345_680.5)


@pytest.mark.parametrize(
    ('raw_comm', 'expected_name'),
    [
        (b'Web Content', 'Web Content'),
        (b'foo (bar) baz', 'foo (bar) baz'),
        (b'a) b) c', 'a) b) c'),
        (b'foo)', 'foo)'),
        (b') ', ') '),
        (b'123 (456) S 1 2 3', '123 (456) S 1 2 3'),
        (b'line1\nline2\t', 'line1\nline2\t'),
        (b'line1\r\nline2', 'line1\r\nline2'),
        (b'', ''),
        (b'kworker/0:1-events', 'kworker/0:1-events'),
        ('中文-worker'.encode('utf-8'), '中文-worker'),
        (b'bad\xff\xfe', 'bad\ufffd\ufffd'),
    ],
)
def test_info_parses_weird_process_names(
    tmp_path: Path,
    raw_comm: bytes,
    expected_name: str,
) -> None:
    proc = tmp_path / 'proc'
    _write_boot_stat(proc, btime=1_700_000_000)
    _make_pid_dir(proc, 515, stat_bytes=_stat_line(515, raw_comm, ppid=321, start=98_765))

    source = LinuxSource(proc, clock_ticks=100)
    info = source.info(515)
    assert info.pid == 515
    assert info.ppid == 321
    assert info.start == 98_765
    assert info.started_at == pytest.approx(1_700_000_987.65)
    assert info.name == expected_name


@pytest.mark.parametrize(
    'bad_stat',
    [
        b'',
        b'   \n',
        b'999 (python3) S 1 999 999 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n',  # pid mismatch
        b'42 (unterminated S 1 42 42 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n',
        b'42 (a) b',  # truncated after embedded ') '
        b'42 (python3) S 1 42 42 0 -1 0 0 0 0 0 0 0 0 0 20 0 1\n',  # <20 fields
        b'42 (python3) SS 1 42 42 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n',  # bad state
        b'42 (python3) S -1 42 42 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n',  # negative ppid
        b'42 (python3) S 1 42 42 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 -100\n',  # negative start
        b'42 (python3) S 1 42 42 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 1_000\n',  # underscore int
        b'42 (python3) S 1 42 42 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 100\nextra\n',  # multi-line
        b'42 (py\x00thon) S 1 42 42 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 100\n',  # NUL byte
    ],
)
def test_info_rejects_malformed_pid_stat(tmp_path: Path, bad_stat: bytes) -> None:
    proc = tmp_path / 'proc'
    _write_boot_stat(proc)
    _make_pid_dir(proc, 42, stat_bytes=bad_stat)

    source = LinuxSource(proc, clock_ticks=100)
    with pytest.raises(ValueError):
        source.info(42)


def test_zombie_is_not_a_live_process(tmp_path: Path) -> None:
    proc = tmp_path / 'proc'
    _make_pid_dir(proc, 42, stat_bytes=_stat_line(42, 'codex', state=b'Z'))
    with pytest.raises(ProcessLookupError):
        LinuxSource(proc).info(42)


@pytest.mark.parametrize(
    'bad_boot_stat',
    [
        b'cpu 1 2 3 4\n',  # missing btime
        b'btime_extra 1700000000\n',
        b'btime\n',
        b'btime abc\n',
        b'btime -1\n',
        b'btime 1700000000 extra\n',
        b'btime 1700000000\x00\n',
    ],
)
def test_info_rejects_malformed_boot_stat(tmp_path: Path, bad_boot_stat: bytes) -> None:
    proc = tmp_path / 'proc'
    proc.mkdir()
    (proc / 'stat').write_bytes(bad_boot_stat)
    _make_pid_dir(proc, 42)

    source = LinuxSource(proc, clock_ticks=100)
    with pytest.raises(ValueError):
        source.info(42)


def test_info_rejects_missing_boot_stat_and_bad_sysconf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = tmp_path / 'proc'
    _make_pid_dir(proc, 42)

    with pytest.raises(FileNotFoundError):
        LinuxSource(proc, clock_ticks=100).info(42)

    _write_boot_stat(proc)
    monkeypatch.setattr(os, 'sysconf', lambda _name: -1, raising=False)
    with pytest.raises(ValueError):
        LinuxSource(proc).info(42)


@pytest.mark.parametrize('bad_pid', [0, -1, True, False, '42', 42.5, None])
def test_invalid_pid_rejected_across_all_methods(tmp_path: Path, bad_pid: object) -> None:
    source = LinuxSource(tmp_path)
    with pytest.raises(ValueError):
        source.info(bad_pid)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        source.children(bad_pid)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        source.memory(bad_pid)  # type: ignore[arg-type]


def test_children_merges_deduplicates_and_sorts_across_all_tasks(tmp_path: Path) -> None:
    proc = tmp_path / 'proc'
    _make_pid_dir(
        proc,
        100,
        tasks={
            100: '300 200 ',
            101: '200\t450\n100 ',
            102: '',
            103: '   \n',
        },
    )
    # Non-numeric entries under task/ are ignored.
    (proc / '100' / 'task' / 'ignore-me').mkdir()

    source = LinuxSource(proc)
    assert source.children(100) == [200, 300, 450]

    _make_pid_dir(proc, 105, tasks={105: ''})
    assert source.children(105) == []


def test_children_missing_or_invalid_entries_raise(tmp_path: Path) -> None:
    proc = tmp_path / 'proc'

    # No task directory at all.
    _make_pid_dir(proc, 100)
    with pytest.raises(FileNotFoundError):
        LinuxSource(proc).children(100)

    # Empty task directory (0 thread IDs).
    _make_pid_dir(proc, 101, tasks={})
    with pytest.raises(ValueError):
        LinuxSource(proc).children(101)

    # Missing children file on main thread (e.g. CONFIG_PROC_CHILDREN disabled).
    _make_pid_dir(proc, 102, tasks={102: None})
    with pytest.raises(FileNotFoundError):
        LinuxSource(proc).children(102)

    # Missing children file on worker thread while thread directory still exists.
    _make_pid_dir(proc, 103, tasks={103: '200 ', 104: None})
    with pytest.raises(FileNotFoundError):
        LinuxSource(proc).children(103)

    # Corrupt child tokens.
    for bad_children in (b'200 abc ', b'0 ', b'-5 ', b'200\x00300'):
        _make_pid_dir(proc, 105, tasks={105: bad_children})
        with pytest.raises(ValueError):
            LinuxSource(proc).children(105)


def test_children_ignores_vanished_worker_thread_mid_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = tmp_path / 'proc'
    _make_pid_dir(proc, 100, tasks={100: '200 ', 101: '300 '})

    real_open_dir = linux._open_dir

    def flaky_open_dir(path, *, dir_fd, expected_uid):
        if os.fspath(path) == '101' or Path(os.fspath(path)).name == '101':
            raise FileNotFoundError(errno.ENOENT, 'thread vanished')
        return real_open_dir(path, dir_fd=dir_fd, expected_uid=expected_uid)

    monkeypatch.setattr(linux, '_open_dir', flaky_open_dir)
    assert LinuxSource(proc).children(100) == [200]


def test_memory_parses_realistic_smaps_rollup_and_ignores_similar_keys(tmp_path: Path) -> None:
    proc = tmp_path / 'proc'
    rollup = (
        '55a4c0000000-7fff8f000000 ---p 00000000 00:00 0                          [rollup]\n'
        'Rss:                4096 kB\n'
        'Pss:                2048 kB\n'
        'Pss_Dirty:          1024 kB\n'
        'Pss_Anon:           1024 kB\n'
        'Pss_File:           1024 kB\n'
        'Pss_Shmem:             0 kB\n'
        'Shared_Clean:       2048 kB\n'
        'Private_Dirty:      1024 kB\n'
        'Swap:                512 kB\n'
        'SwapPss:             128 kB\n'
        'Locked:                0 kB\n'
    )
    _make_pid_dir(proc, 200, smaps_rollup=rollup)

    mem = LinuxSource(proc).memory(200)
    assert mem == Memory(
        rss_bytes=4096 * 1024,
        pss_bytes=2048 * 1024,
        swap_pss_bytes=128 * 1024,
        footprint_bytes=None,
    )


def test_memory_distinguishes_zero_from_null_and_never_synthesizes_metrics(tmp_path: Path) -> None:
    proc = tmp_path / 'proc'

    # Explicit zeros stay 0, never None.
    _make_pid_dir(proc, 201, smaps_rollup='Rss: 0 kB\nPss: 0 kB\nSwapPss: 0 kB\n')
    assert LinuxSource(proc).memory(201) == Memory(
        rss_bytes=0,
        pss_bytes=0,
        swap_pss_bytes=0,
        footprint_bytes=None,
    )

    # Missing SwapPss stays None even when Swap is present.
    _make_pid_dir(proc, 202, smaps_rollup='Rss: 100 kB\nPss: 50 kB\nSwap: 64 kB\n')
    assert LinuxSource(proc).memory(202) == Memory(
        rss_bytes=100 * 1024,
        pss_bytes=50 * 1024,
        swap_pss_bytes=None,
        footprint_bytes=None,
    )

    # Missing Pss stays None; never copied from Rss.
    _make_pid_dir(proc, 203, smaps_rollup='Rss: 100 kB\nSwapPss: 4 kB\n')
    assert LinuxSource(proc).memory(203) == Memory(
        rss_bytes=100 * 1024,
        pss_bytes=None,
        swap_pss_bytes=4 * 1024,
        footprint_bytes=None,
    )

    # Missing Rss stays None when Pss is present.
    _make_pid_dir(proc, 204, smaps_rollup='Pss: 12 kB\n')
    assert LinuxSource(proc).memory(204) == Memory(
        rss_bytes=None,
        pss_bytes=12 * 1024,
        swap_pss_bytes=None,
        footprint_bytes=None,
    )


@pytest.mark.parametrize(
    ('unit', 'multiplier'),
    [
        ('B', 1),
        ('kB', 1024),
        ('KB', 1024),
        ('KiB', 1024),
        ('mB', 1024 ** 2),
        ('MB', 1024 ** 2),
        ('MiB', 1024 ** 2),
        ('gB', 1024 ** 3),
        ('GB', 1024 ** 3),
        ('GiB', 1024 ** 3),
        ('tB', 1024 ** 4),
        ('TB', 1024 ** 4),
        ('TiB', 1024 ** 4),
    ],
)
def test_memory_parses_size_units(tmp_path: Path, unit: str, multiplier: int) -> None:
    proc = tmp_path / 'proc'
    rollup = f'Rss:\t  3\t{unit}\r\nPss: 2 {unit}\r\nSwapPss: 1 {unit}\r\n'
    _make_pid_dir(proc, 210, smaps_rollup=rollup)

    mem = LinuxSource(proc).memory(210)
    assert mem == Memory(
        rss_bytes=3 * multiplier,
        pss_bytes=2 * multiplier,
        swap_pss_bytes=1 * multiplier,
        footprint_bytes=None,
    )


@pytest.mark.parametrize(
    'bad_rollup',
    [
        b'',  # empty (e.g. zombie / no mm)
        b'   \n',
        b'55a4c0000000-7fff8f000000 ---p 00000000 00:00 0 [rollup]\nLocked: 0 kB\n',  # no tracked metrics
        b'Rss: 120\n',  # missing unit
        b'Rss: 120 kb\n',  # lowercase b (bits / unknown unit)
        b'Rss: 120 pages\n',  # unknown unit
        b'Rss: 120 kB extra\n',  # trailing token
        b'Pss: -4 kB\n',  # negative
        b'Pss: 1.5 kB\n',  # non-integer
        b'SwapPss: 1_000 kB\n',  # underscore literal
        b'Rss: 10 kB\nRss: 20 kB\n',  # duplicate field (multi-VMA smaps)
        b'Rss: 10 kB\x00\n',  # NUL byte
        b'Rss: 10 kB\n\xff\xfe\n',  # invalid UTF-8
    ],
)
def test_memory_rejects_invalid_or_unavailable_smaps_rollup(tmp_path: Path, bad_rollup: bytes) -> None:
    proc = tmp_path / 'proc'
    _make_pid_dir(proc, 220, smaps_rollup=bad_rollup)

    with pytest.raises(ValueError):
        LinuxSource(proc).memory(220)


def test_memory_missing_smaps_rollup_raises_file_not_found(tmp_path: Path) -> None:
    proc = tmp_path / 'proc'
    _make_pid_dir(proc, 221)

    with pytest.raises(FileNotFoundError):
        LinuxSource(proc).memory(221)


def test_current_user_only_enforced_across_all_methods(tmp_path: Path) -> None:
    proc = tmp_path / 'proc'
    _write_boot_stat(proc)
    _make_pid_dir(
        proc,
        300,
        smaps_rollup='Rss: 10 kB\nPss: 5 kB\nSwapPss: 0 kB\n',
        tasks={300: '301 '},
    )

    other_uid = (os.geteuid() if hasattr(os, 'geteuid') else 1000) + 1
    source = LinuxSource(proc, uid=other_uid, clock_ticks=100)

    with pytest.raises(PermissionError) as info_exc:
        source.info(300)
    assert info_exc.value.errno == errno.EACCES

    with pytest.raises(PermissionError):
        source.children(300)

    with pytest.raises(PermissionError):
        source.memory(300)


@pytest.mark.skipif(not _POSIX_PERMS_ENFORCED, reason='root bypasses file mode bits')
def test_unreadable_proc_files_raise_permission_error(tmp_path: Path) -> None:
    proc = tmp_path / 'proc'
    _write_boot_stat(proc)
    pid_dir = _make_pid_dir(
        proc,
        310,
        smaps_rollup='Rss: 10 kB\nPss: 5 kB\nSwapPss: 0 kB\n',
        tasks={310: ''},
    )
    rollup = pid_dir / 'smaps_rollup'
    rollup.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            LinuxSource(proc, clock_ticks=100).memory(310)
    finally:
        rollup.chmod(0o600)


@pytest.mark.skipif(not hasattr(os, 'symlink'), reason='requires symlink support')
def test_symlinks_and_non_regular_files_are_rejected(tmp_path: Path) -> None:
    proc = tmp_path / 'proc'
    _write_boot_stat(proc)
    real_dir = _make_pid_dir(
        proc,
        400,
        smaps_rollup='Rss: 10 kB\nPss: 5 kB\nSwapPss: 0 kB\n',
        tasks={400: ''},
    )
    source = LinuxSource(proc, clock_ticks=100)

    # Symlinked PID directory.
    os.symlink(real_dir, proc / '401')
    with pytest.raises(OSError):
        source.info(401)

    # Symlinked smaps_rollup inside PID directory.
    pid_402 = _make_pid_dir(proc, 402, tasks={402: ''})
    os.symlink(real_dir / 'smaps_rollup', pid_402 / 'smaps_rollup')
    with pytest.raises(OSError):
        source.memory(402)

    # Non-regular file (directory) at smaps_rollup.
    pid_403 = _make_pid_dir(proc, 403)
    (pid_403 / 'smaps_rollup').mkdir()
    with pytest.raises(ValueError):
        source.memory(403)

    # Symlinked /proc/stat.
    proc_link_boot = tmp_path / 'proc_link_boot'
    _make_pid_dir(proc_link_boot, 404)
    os.symlink(proc / 'stat', proc_link_boot / 'stat')
    with pytest.raises(OSError):
        LinuxSource(proc_link_boot, clock_ticks=100).info(404)


def test_bounded_reads_and_caps_raise_value_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = tmp_path / 'proc'
    _write_boot_stat(proc)
    _make_pid_dir(
        proc,
        500,
        smaps_rollup='Rss: 10 kB\nPss: 5 kB\nSwapPss: 0 kB\n',
        tasks={500: '501 502 503 ', 504: '505 '},
    )

    source = LinuxSource(proc, clock_ticks=100)

    monkeypatch.setattr(linux, 'MAX_PID_STAT_BYTES', 16)
    with pytest.raises(ValueError):
        source.info(500)
    monkeypatch.undo()

    monkeypatch.setattr(linux, 'MAX_SMAPS_ROLLUP_BYTES', 16)
    with pytest.raises(ValueError):
        source.memory(500)
    monkeypatch.undo()

    monkeypatch.setattr(linux, 'MAX_CHILDREN_BYTES', 4)
    with pytest.raises(ValueError):
        source.children(500)
    monkeypatch.undo()

    monkeypatch.setattr(linux, 'MAX_TASKS', 1)
    with pytest.raises(ValueError):
        source.children(500)
    monkeypatch.undo()

    monkeypatch.setattr(linux, 'MAX_CHILDREN', 2)
    with pytest.raises(ValueError):
        source.children(500)
    monkeypatch.undo()

    monkeypatch.setattr(linux, 'MAX_BOOT_STAT_BYTES', 32)
    with pytest.raises(ValueError):
        LinuxSource(proc, clock_ticks=100).info(500)


def test_no_system_scan_and_no_env_or_argv_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proc = tmp_path / 'proc'
    _write_boot_stat(proc)
    pid_dir = _make_pid_dir(
        proc,
        600,
        comm='ccb-worker',
        ppid=10,
        start=1000,
        smaps_rollup='Rss: 64 kB\nPss: 32 kB\nSwapPss: 0 kB\n',
        tasks={600: '601 '},
    )
    (pid_dir / 'environ').write_bytes(b'API_SECRET=DO_NOT_READ_ENV\x00')
    (pid_dir / 'cmdline').write_bytes(b'python3\x00--token=DO_NOT_READ_ARGV\x00')
    # Sibling PID that must never be touched.
    _make_pid_dir(proc, 9999, comm='unrelated')

    opened: list[str] = []
    scanned: list[object] = []
    real_open = os.open
    real_scandir = os.scandir

    def spy_open(path, flags, *args, **kwargs):
        opened.append(os.fspath(path))
        return real_open(path, flags, *args, **kwargs)

    def spy_scandir(path='.'):
        scanned.append(path)
        return real_scandir(path)

    def forbid_listdir(_path='.'):
        raise AssertionError('listdir must not be used')

    source = LinuxSource(proc, clock_ticks=100)
    monkeypatch.setattr(os, 'open', spy_open)
    monkeypatch.setattr(os, 'scandir', spy_scandir)
    monkeypatch.setattr(os, 'listdir', forbid_listdir)

    info = source.info(600)
    mem = source.memory(600)
    assert scanned == []

    kids = source.children(600)
    assert kids == [601]
    assert len(scanned) == 1
    assert scanned[0] != proc and scanned[0] != str(proc)

    forbidden_fragments = ('environ', 'cmdline', 'exe', 'cwd', 'maps', 'status', '9999')
    for target in opened:
        name = Path(target).name
        assert name not in forbidden_fragments, f'unexpectedly opened {target}'
        assert '9999' not in target

    rendered = f'{info!r} {mem!r}'
    assert 'DO_NOT_READ_ENV' not in rendered
    assert 'DO_NOT_READ_ARGV' not in rendered


@pytest.mark.skipif(sys.platform != 'linux', reason='requires Linux /proc')
def test_linux_self_process_smoke() -> None:
    source = LinuxSource()
    assert source.platform == 'linux'

    pid = os.getpid()
    info = source.info(pid)
    assert info.pid == pid
    assert info.ppid == os.getppid()
    assert isinstance(info.start, int) and info.start >= 0
    assert isinstance(info.started_at, float)
    assert 0 < info.started_at <= time.time() + 5.0
    assert isinstance(info.name, str) and len(info.name) > 0
    assert source.info(pid) == info

    if Path(f'/proc/{pid}/smaps_rollup').exists():
        mem = source.memory(pid)
        assert mem.footprint_bytes is None
        assert mem.rss_bytes is not None and mem.rss_bytes > 0
        assert mem.pss_bytes is not None and 0 < mem.pss_bytes <= mem.rss_bytes
        assert mem.swap_pss_bytes is None or mem.swap_pss_bytes >= 0

    proc = subprocess.Popen(
        [sys.executable, '-c', 'import sys; sys.stdin.read()'],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        kids = source.children(pid)
        assert proc.pid in kids
        assert pid not in kids

        child_info = source.info(proc.pid)
        assert child_info.pid == proc.pid
        assert child_info.ppid == pid
        assert child_info.start >= info.start
    finally:
        if proc.stdin is not None:
            proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
