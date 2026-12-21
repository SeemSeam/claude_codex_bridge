from __future__ import annotations

import builtins
import errno
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from resource_usage import disk
from resource_usage.discovery import resolve_project
from resource_usage.disk import scan_allocated
from rust_helpers import RUST_HELPER_BIN_ENV
from rust_helpers_storage import RUST_STORAGE_SCAN_ENV
from storage.paths import PathLayout
from storage_classification import summarize_storage
from storage_classification.service import classify_relative_path

pytestmark = pytest.mark.skipif(
    not hasattr(os.stat_result, 'st_blocks') or not hasattr(os, 'symlink'),
    reason='allocated-block accounting needs POSIX lstat blocks and symlinks',
)

SENTINEL_NAME = 'credential-token-DO-NOT-LEAK.json'
SENTINEL_BODY = 'BEGIN-PRIVATE-KEY-SENTINEL-BODY'


def _project(*roots: tuple[str, Path], errors: dict[str, int] | None = None) -> SimpleNamespace:
    return SimpleNamespace(project_root=roots[0][1].parent, roots=roots, errors_by_reason=errors or {})


def _ccb(tmp_path: Path) -> Path:
    ccb = tmp_path.resolve() / 'repo' / '.ccb'
    ccb.mkdir(parents=True)
    return ccb


def _write(path: Path, size: int, text: str = 'x') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode('utf-8')
    if size == 0:
        path.write_bytes(b'')
    else:
        repeats = (size + len(data) - 1) // len(data)
        path.write_bytes((data * repeats)[:size])
    return path


def _sparse(path: Path, size: int = 1 << 30) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('wb') as handle:
        handle.write(b'\x01' * 4096)
        handle.seek(size - 4096)
        handle.write(b'\x02' * 4096)
    return path


def _blocks(path: Path) -> int:
    return path.lstat().st_blocks * 512


def _measure(root: Path, *, skip_dirs: set[Path] | None = None) -> dict[str, int]:
    """Independent lstat oracle over every path below ``root``; links are never followed."""
    blocked = skip_dirs or set()
    seen: set[tuple[int, int]] = set()
    total = {'logical_bytes': 0, 'allocated_bytes': 0, 'directory_bytes': 0, 'file_count': 0}

    def take(path: Path, *, directory: bool) -> None:
        st = path.lstat()
        if (st.st_dev, st.st_ino) not in seen:
            seen.add((st.st_dev, st.st_ino))
            total['allocated_bytes'] += st.st_blocks * 512
            if directory:
                total['directory_bytes'] += st.st_blocks * 512
        if not directory:
            total['logical_bytes'] += st.st_size
            total['file_count'] += 1

    take(root, directory=True)
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        next_dirs: list[str] = []
        for name in dirnames:
            candidate = current_path / name
            is_link = candidate.is_symlink()
            take(candidate, directory=not is_link)
            if not is_link and candidate not in blocked:
                next_dirs.append(name)
        dirnames[:] = next_dirs
        for name in filenames:
            take(current_path / name, directory=False)
    return total


def _snapshot(root: Path) -> list[tuple[object, ...]]:
    rows: list[tuple[object, ...]] = []
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        for name in [*dirnames, *filenames]:
            path = Path(current) / name
            st = path.lstat()
            rows.append((path.relative_to(root).as_posix(), st.st_mode, st.st_size, st.st_mtime_ns, st.st_ino))
    return sorted(rows)


def _stable(report: dict[str, object]) -> dict[str, object]:
    stable = dict(report)
    del stable['observed_at']
    return stable


def _du_bytes(root: Path) -> int | None:
    if sys.platform != 'linux' or shutil.which('du') is None:
        return None
    output = subprocess.run(['du', '-s', '-B1', str(root)], check=True, capture_output=True, text=True).stdout
    return int(output.split()[0])


class _Reversed:
    """Yields a real directory listing in reverse order."""

    def __init__(self, entries) -> None:
        try:
            self._entries = list(entries)
        finally:
            entries.close()

    def __iter__(self):
        return self

    def __next__(self):
        if not self._entries:
            raise StopIteration
        return self._entries.pop()

    def close(self) -> None:
        return None


class _Chain:
    """Yields extra fake entries before the real listing of a directory."""

    def __init__(self, extra: list, entries) -> None:
        self._extra = list(extra)
        self._entries = entries

    def __iter__(self):
        return self

    def __next__(self):
        if self._extra:
            return self._extra.pop(0)
        return next(self._entries)

    def close(self) -> None:
        self._entries.close()


class _Vanishing:
    """Deletes a file right after its entry is listed, before the scanner can lstat it."""

    def __init__(self, entries, victim: Path) -> None:
        self._entries = entries
        self._victim = victim

    def __iter__(self):
        return self

    def __next__(self):
        entry = next(self._entries)
        if entry.name == self._victim.name and self._victim.exists():
            self._victim.unlink()
        return entry

    def close(self) -> None:
        self._entries.close()


class _FakeEntry:
    def __init__(self, path: Path, *, mode: int, dev: int, ino: int, blocks: int | None = 8) -> None:
        self.path = str(path)
        self.name = path.name
        fields = {'st_mode': mode, 'st_dev': dev, 'st_ino': ino, 'st_nlink': 1, 'st_size': 0}
        if blocks is not None:
            fields['st_blocks'] = blocks
        self._stat = SimpleNamespace(**fields)

    def stat(self, follow_symlinks: bool = True):
        return self._stat


def test_scan_matches_independent_lstat_and_du_for_blocks_directories_and_sparse_files(tmp_path: Path) -> None:
    ccb = _ccb(tmp_path)
    _write(ccb / 'ccb.config', 4096)
    sparse = _sparse(ccb / 'history' / 'huge.jsonl')
    _write(ccb / 'empty', 0)
    _write(ccb / 'ccbd' / 'nest' / 'state.json', 100)
    os.symlink('ccb.config', ccb / 'config-link')
    expected = _measure(ccb)

    report = scan_allocated(resolve_project(ccb.parent))

    assert report['schema_version'] == 1
    assert report['report'] == 'storage_allocated'
    assert report['scope'] == 'project'
    assert report['coverage'] == 'complete'
    assert report['errors_by_reason'] == {}
    assert report['logical_bytes'] == expected['logical_bytes']
    assert report['directory_bytes'] == expected['directory_bytes']
    assert report['allocated_bytes'] == expected['allocated_bytes']
    assert report['file_count'] == expected['file_count'] == 5
    assert report['shared_bytes'] == 0
    if sparse.lstat().st_blocks * 512 < sparse.lstat().st_size:
        assert report['logical_bytes'] > report['allocated_bytes']
    assert sum(item['allocated_bytes'] for item in report['by_class'].values()) + report['directory_bytes'] == (
        report['allocated_bytes']
    )
    assert sum(item['logical_bytes'] for item in report['by_class'].values()) == report['logical_bytes']
    assert sum(item['file_count'] for item in report['by_class'].values()) == report['file_count']
    assert set(report['by_class']) == {'authority', 'user_content', 'unknown'}
    assert report['by_agent'] == {}
    assert report['by_provider'] == {}
    du_bytes = _du_bytes(ccb)
    if du_bytes is not None:
        assert du_bytes == report['allocated_bytes']


def test_hard_links_across_agents_count_once_as_shared_whatever_the_traversal_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ccb = _ccb(tmp_path)
    (ccb / 'workspaces' / 'bruno').mkdir(parents=True)
    target = _write(ccb / 'workspaces' / 'anna' / 'out.bin', 5000)
    os.link(target, ccb / 'workspaces' / 'bruno' / 'out.bin')
    os.link(target, tmp_path / 'outside.bin')  # link outside every scanned root
    size = target.stat().st_size
    allocated = _blocks(target)
    forward = scan_allocated(_project(('project', ccb)))

    with monkeypatch.context() as patch:
        real_scandir = os.scandir
        patch.setattr(os, 'scandir', lambda path: _Reversed(real_scandir(path)))
        backward = scan_allocated(_project(('project', ccb)))

    assert _stable(forward) == _stable(backward)
    for report in (forward, backward):
        assert report['coverage'] == 'complete'
        assert report['logical_bytes'] == 2 * size
        assert report['file_count'] == 2
        assert report['allocated_bytes'] == _measure(ccb)['allocated_bytes']
        assert report['shared_bytes'] == allocated
        assert report['by_agent'] == {
            'anna': {'logical_bytes': size, 'allocated_bytes': 0, 'file_count': 1},
            'bruno': {'logical_bytes': size, 'allocated_bytes': 0, 'file_count': 1},
            'shared': {'logical_bytes': 0, 'allocated_bytes': allocated, 'file_count': 0},
        }
        assert report['by_class'] == {
            'workspace': {'logical_bytes': 2 * size, 'allocated_bytes': allocated, 'file_count': 2},
        }
        assert report['by_provider'] == {}


def test_hard_links_across_class_agent_and_provider_move_to_shared_in_every_view(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ccb = _ccb(tmp_path)
    first = _write(ccb / 'agents' / 'anna' / 'provider-state' / 'codex' / 'home' / '.cache' / 'blob', 4096)
    claude_sessions = ccb / 'agents' / 'bruno' / 'provider-state' / 'claude' / 'home' / '.claude' / 'projects'
    claude_sessions.mkdir(parents=True)
    os.link(first, claude_sessions / 'trace.jsonl')
    size = first.stat().st_size
    allocated = _blocks(first)

    forward = scan_allocated(_project(('project', ccb)))
    real_scandir = os.scandir
    monkeypatch.setattr(os, 'scandir', lambda path: _Reversed(real_scandir(path)))
    backward = scan_allocated(_project(('project', ccb)))

    assert _stable(forward) == _stable(backward)
    shared = {'logical_bytes': 0, 'allocated_bytes': allocated, 'file_count': 0}
    assert forward['shared_bytes'] == allocated
    assert forward['by_agent'] == {
        'anna': {'logical_bytes': size, 'allocated_bytes': 0, 'file_count': 1},
        'bruno': {'logical_bytes': size, 'allocated_bytes': 0, 'file_count': 1},
        'shared': shared,
    }
    assert forward['by_class'] == {
        'rebuildable_cache': {'logical_bytes': size, 'allocated_bytes': 0, 'file_count': 1},
        'session': {'logical_bytes': size, 'allocated_bytes': 0, 'file_count': 1},
        'shared': shared,
    }
    assert forward['rebuildable_cache'] == [{
        'project': 'project', 'agent': 'anna', 'provider': 'codex',
        'logical_bytes': size, 'allocated_bytes': 0, 'file_count': 1,
    }]
    assert forward['by_provider'] == {
        'claude': {'logical_bytes': size, 'allocated_bytes': 0, 'file_count': 1},
        'codex': {'logical_bytes': size, 'allocated_bytes': 0, 'file_count': 1},
        'shared': shared,
    }


def test_hard_links_between_agent_and_shared_cache_are_order_independent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ccb = _ccb(tmp_path)
    agent_blob = _write(ccb / 'agents' / 'anna' / 'provider-state' / 'codex' / 'home' / '.cache' / 'blob', 4096)
    (ccb / 'shared-cache' / 'codex').mkdir(parents=True)
    os.link(agent_blob, ccb / 'shared-cache' / 'codex' / 'blob')
    allocated = _blocks(agent_blob)

    forward = scan_allocated(_project(('project', ccb)))
    real_scandir = os.scandir
    monkeypatch.setattr(os, 'scandir', lambda path: _Reversed(real_scandir(path)))
    backward = scan_allocated(_project(('project', ccb)))

    assert _stable(forward) == _stable(backward)
    assert forward['shared_bytes'] == allocated
    assert forward['by_agent'] == {
        'anna': {'logical_bytes': 4096, 'allocated_bytes': 0, 'file_count': 1},
        'shared': {'logical_bytes': 0, 'allocated_bytes': allocated, 'file_count': 0},
    }
    assert forward['by_class'] == {
        'rebuildable_cache': {'logical_bytes': 8192, 'allocated_bytes': allocated, 'file_count': 2},
    }
    assert forward['rebuildable_cache'] == [
        {'project': 'project', 'agent': None, 'provider': 'codex',
         'logical_bytes': 4096, 'allocated_bytes': allocated, 'file_count': 1},
        {'project': 'project', 'agent': 'anna', 'provider': 'codex',
         'logical_bytes': 4096, 'allocated_bytes': 0, 'file_count': 1},
    ]
    assert forward['by_provider'] == {
        'codex': {'logical_bytes': 8192, 'allocated_bytes': allocated, 'file_count': 2},
    }


def test_hard_links_inside_one_bucket_are_counted_once_for_that_bucket(tmp_path: Path) -> None:
    ccb = _ccb(tmp_path)
    cache = ccb / 'agents' / 'anna' / 'provider-state' / 'codex' / 'home' / '.cache'
    target = _write(cache / 'a' / 'blob', 3000)
    (cache / 'b').mkdir(parents=True)
    os.link(target, cache / 'b' / 'blob')

    report = scan_allocated(_project(('project', ccb)))

    allocated = _blocks(target)
    assert report['coverage'] == 'complete'
    assert report['shared_bytes'] == 0
    assert 'shared' not in report['by_agent']
    assert report['by_agent'] == {'anna': {'logical_bytes': 6000, 'allocated_bytes': allocated, 'file_count': 2}}
    assert report['by_provider'] == {'codex': {'logical_bytes': 6000, 'allocated_bytes': allocated, 'file_count': 2}}
    assert report['by_class'] == {'rebuildable_cache': {'logical_bytes': 6000, 'allocated_bytes': allocated, 'file_count': 2}}
    assert report['rebuildable_cache'] == [{
        'project': 'project', 'agent': 'anna', 'provider': 'codex', **report['by_class']['rebuildable_cache'],
    }]


def test_workspace_and_omp_history_are_attributed_to_their_agent(tmp_path: Path) -> None:
    ccb = _ccb(tmp_path)
    output = _write(ccb / 'workspaces' / 'anna' / 'out.bin', 1000)
    _write(ccb / 'workspaces' / 'groups' / 'squad' / 'shared.bin', 2000)
    _write(ccb / 'workspaces' / 'workgroups' / 'tx1' / 'merge.bin', 500)
    _write(ccb / 'workspaces' / 'README', 10)
    transcript = _write(
        ccb / 'agents' / 'ompy' / 'provider-state' / 'omp' / 'home' / '.omp' / 'agent' / 'sessions' / 'proj' / 's1.jsonl',
        3000,
    )
    omp_secret = _write(
        ccb / 'agents' / 'ompy' / 'provider-state' / 'omp' / 'home' / '.omp' / 'agent' / 'agent.db',
        400,
    )
    state = _write(ccb / 'ccbd' / 'state.json', 50)

    report = scan_allocated(_project(('project', ccb)))

    assert report['coverage'] == 'complete'
    assert report['by_agent']['anna'] == {'logical_bytes': 1000, 'allocated_bytes': _blocks(output), 'file_count': 1}
    assert report['by_agent']['ompy'] == {
        'logical_bytes': 3400,
        'allocated_bytes': _blocks(transcript) + _blocks(omp_secret),
        'file_count': 2,
    }
    assert set(report['by_agent']) == {'anna', 'ompy'}
    assert report['by_provider'] == {'omp': report['by_agent']['ompy']}
    assert report['by_class']['session'] == {'logical_bytes': 3000, 'allocated_bytes': _blocks(transcript), 'file_count': 1}
    assert report['by_class']['secret'] == {'logical_bytes': 400, 'allocated_bytes': _blocks(omp_secret), 'file_count': 1}
    assert report['by_class']['workspace']['logical_bytes'] == 3510
    assert report['by_class']['workspace']['file_count'] == 4
    assert report['by_class']['authority'] == {'logical_bytes': 50, 'allocated_bytes': _blocks(state), 'file_count': 1}


def test_relocated_runtime_roots_are_scanned_once_regardless_of_order(tmp_path: Path) -> None:
    ccb = _ccb(tmp_path)
    _write(ccb / 'ccbd' / 'state.json', 100)
    runtime = tmp_path.resolve() / 'runtime' / 'p1'
    runtime_file = _write(runtime / 'agents' / 'anna' / 'runtime.json', 200)

    both = scan_allocated(_project(('project', ccb), ('runtime', runtime)))
    reversed_order = scan_allocated(_project(('runtime', runtime), ('project', ccb)))

    assert _stable(both) == _stable(reversed_order)
    assert both['coverage'] == 'complete'
    assert both['allocated_bytes'] == _measure(ccb)['allocated_bytes'] + _measure(runtime)['allocated_bytes']
    assert both['by_agent'] == {'anna': {'logical_bytes': 200, 'allocated_bytes': _blocks(runtime_file), 'file_count': 1}}

    # Repeating the same physical root or nesting a runtime root inside .ccb counts every object once.
    nested = ccb / 'runtime-state'
    _write(nested / 'agents' / 'bruno' / 'runtime.json', 300)
    single = scan_allocated(_project(('project', ccb)))
    assert _stable(scan_allocated(_project(('project', ccb), ('runtime', ccb)))) == _stable(single)
    nested_report = scan_allocated(_project(('project', ccb), ('runtime', nested)))
    nested_reversed = scan_allocated(_project(('runtime', nested), ('project', ccb)))
    assert _stable(nested_report) == _stable(nested_reversed)
    assert nested_report['allocated_bytes'] == _measure(ccb)['allocated_bytes']
    assert nested_report['by_agent']['bruno']['file_count'] == 1
    assert nested_report['by_class']['authority']['file_count'] == 2


def test_links_are_never_followed_and_roots_reached_through_links_return_null_allocated(tmp_path: Path) -> None:
    base = tmp_path.resolve()
    ccb = base / 'repo' / '.ccb'
    ccb.mkdir(parents=True)
    outside = _write(base / 'outside' / 'big.bin', 100_000)
    _write(ccb / 'ccbd' / 'state.json', 100)
    os.symlink(outside, ccb / 'file-link')
    os.symlink(base / 'outside', ccb / 'dir-link')
    os.symlink('dir-link', ccb / 'loop-a')
    os.symlink('loop-a', ccb / 'loop-b')
    os.symlink('missing', ccb / 'dangling')

    report = scan_allocated(_project(('project', ccb)))

    expected = _measure(ccb)
    assert report['coverage'] == 'complete'
    assert report['errors_by_reason'] == {}
    assert report['allocated_bytes'] == expected['allocated_bytes']
    assert report['logical_bytes'] == expected['logical_bytes']
    assert report['file_count'] == expected['file_count'] == 6
    assert report['allocated_bytes'] < outside.stat().st_size

    linked_root = base / 'linked.ccb'
    os.symlink(ccb, linked_root)
    os.symlink(base / 'repo', base / 'alias')
    for root in (linked_root, base / 'alias' / '.ccb'):
        rejected = scan_allocated(_project(('project', root)))
        assert rejected['coverage'] == 'partial'
        assert rejected['errors_by_reason'] == {'root_via_symlink': 1}
        assert (rejected['allocated_bytes'], rejected['directory_bytes'], rejected['shared_bytes']) == (None, None, None)
        assert (rejected['logical_bytes'], rejected['file_count']) == (None, None)


def test_missing_and_non_directory_roots_report_partial_and_never_fabricate_zero(tmp_path: Path) -> None:
    base = tmp_path.resolve()
    missing = scan_allocated(_project(('project', base / 'absent' / '.ccb')))
    assert _stable(missing) == {
        'schema_version': 1,
        'report': 'storage_allocated',
        'scope': 'project',
        'coverage': 'partial',
        'errors_by_reason': {'root_missing': 1},
        'logical_bytes': None,
        'allocated_bytes': None,
        'directory_bytes': None,
        'shared_bytes': None,
        'file_count': None,
        'by_agent': {},
        'by_class': {},
        'by_provider': {},
        'rebuildable_cache': [],
    }

    not_a_directory = _write(base / 'repo' / 'ccb-file', 10)
    report = scan_allocated(_project(('project', not_a_directory)))
    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {'root_not_directory': 1}
    assert (report['allocated_bytes'], report['directory_bytes'], report['shared_bytes']) == (None, None, None)


def test_directories_on_another_device_are_not_crossed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ccb = _ccb(tmp_path)
    _write(ccb / 'ccb.config', 10)
    foreign = _FakeEntry(ccb / 'mnt', mode=stat.S_IFDIR | 0o755, dev=ccb.stat().st_dev + 1, ino=10**9)
    mounted_file = _FakeEntry(ccb / 'bind', mode=stat.S_IFREG | 0o600, dev=ccb.stat().st_dev + 1, ino=10**9 + 1)
    opened: list[str] = []
    real_directory = disk._Directory

    def directory(path, *args):
        opened.append(os.fspath(path))
        listing = real_directory(path, *args)
        if os.fspath(path) == str(ccb):
            listing.entries = _Chain([foreign, mounted_file], listing.entries)
        return listing

    monkeypatch.setattr(disk, '_Directory', directory)

    report = scan_allocated(_project(('project', ccb)))

    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {'mount_point_skipped': 2}
    assert report['file_count'] == 1
    assert str(ccb / 'mnt') not in opened
    assert report['allocated_bytes'] == _measure(ccb)['allocated_bytes']


@pytest.mark.parametrize(
    ('code', 'reason'),
    ((errno.EACCES, 'permission_denied'), (errno.ENOENT, 'vanished'), (errno.EIO, 'io_error')),
)
def test_scan_errors_are_reported_as_sanitized_reason_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    reason: str,
) -> None:
    ccb = _ccb(tmp_path)
    _write(ccb / 'ccb.config', 10)
    _write(ccb / 'sub' / 'x', 20)
    real_directory = disk._Directory

    def directory(path, *args):
        if os.fspath(path) == str(ccb / 'sub'):
            raise OSError(code, os.strerror(code), 'private-name')
        return real_directory(path, *args)

    monkeypatch.setattr(disk, '_Directory', directory)

    report = scan_allocated(_project(('project', ccb)))

    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {reason: 1}
    assert report['by_class']['authority']['file_count'] == 1
    assert 'private-name' not in json.dumps(report)


@pytest.mark.parametrize('removed', ('file', 'directory'))
def test_entries_vanishing_mid_scan_are_reported_as_partial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    removed: str,
) -> None:
    ccb = _ccb(tmp_path)
    _write(ccb / 'ccb.config', 10)
    victim = _write(ccb / 'sub' / 'victim', 20)
    _write(ccb / 'sub' / 'keeper', 30)
    real_directory = disk._Directory

    def directory(path, *args):
        if path == str(ccb / 'sub') and removed == 'directory':
            shutil.rmtree(ccb / 'sub')
        listing = real_directory(path, *args)
        if path == str(ccb / 'sub'):
            listing.entries = _Vanishing(listing.entries, victim)
        return listing

    monkeypatch.setattr(disk, '_Directory', directory)

    report = scan_allocated(_project(('project', ccb)))

    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {'vanished': 1}
    assert report['by_class']['authority']['file_count'] == 1
    assert report['file_count'] == (2 if removed == 'file' else 1)


@pytest.mark.skipif(not disk._FD_SCAN, reason='requires directory descriptors')
def test_directory_swapped_for_symlink_between_stat_and_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ccb = _ccb(tmp_path)
    (ccb / 'sub').mkdir()
    outside = _write(tmp_path / 'outside' / SENTINEL_NAME, 10000)
    real_open = os.open

    def swap(path, flags, **kwargs):
        if path == 'sub':
            (ccb / 'sub').rmdir()
            (ccb / 'sub').symlink_to(outside.parent)
        return real_open(path, flags, **kwargs)

    monkeypatch.setattr(os, 'open', swap)
    report = scan_allocated(_project(('project', ccb)))
    assert report['coverage'] == 'partial'
    assert report['file_count'] == report['logical_bytes'] == 0


def test_bucket_names_do_not_expose_arbitrary_file_or_provider_names(tmp_path: Path) -> None:
    ccb = _ccb(tmp_path)
    _write(ccb / 'runtime' / 'memory' / 'private-notes.md', 1)
    _write(ccb / 'shared-cache' / 'private-service' / 'data', 1)
    _write(ccb / 'workspaces' / 'private\nname' / 'data', 1)
    _write(ccb / '.codex-worker-one-session', 2)
    report = scan_allocated(_project(('project', ccb)))
    assert 'private' not in json.dumps(report)
    assert report['by_agent']['worker-one']['logical_bytes'] == 2
    assert report['logical_bytes'] == 5


@pytest.mark.skipif(hasattr(os, 'geteuid') and os.geteuid() == 0, reason='root bypasses file mode bits')
def test_unreadable_subtree_and_root_report_partial_without_fabricating_zero(tmp_path: Path) -> None:
    ccb = _ccb(tmp_path)
    _write(ccb / 'ccb.config', 10)
    locked = ccb / 'agents' / 'anna' / 'provider-state' / 'omp' / 'home' / '.omp'
    _write(locked / 'agent' / 'agent.db', 700)
    database = _write(ccb / 'agents' / 'bruno' / 'provider-state' / 'codex' / 'home' / 'state_5.sqlite', 900)
    expected = _measure(ccb, skip_dirs={locked})
    locked.chmod(0o000)
    database.chmod(0o000)
    try:
        report = scan_allocated(_project(('project', ccb)))
    finally:
        locked.chmod(0o700)
        database.chmod(0o600)

    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {'permission_denied': 1}
    assert report['by_class']['authority']['file_count'] == 1
    assert 'anna' not in report['by_agent']
    assert report['by_agent']['bruno'] == {'logical_bytes': 900, 'allocated_bytes': _blocks(database), 'file_count': 1}
    assert report['logical_bytes'] == 910
    assert report['allocated_bytes'] == expected['allocated_bytes']

    # When the root itself cannot be listed, allocated totals stay null rather than 0.
    ccb.chmod(0o000)
    try:
        blocked_root = scan_allocated(_project(('project', ccb)))
    finally:
        ccb.chmod(0o700)
    assert blocked_root['coverage'] == 'partial'
    assert blocked_root['errors_by_reason'] == {'permission_denied': 1}
    assert (blocked_root['allocated_bytes'], blocked_root['directory_bytes'], blocked_root['shared_bytes']) == (
        None,
        None,
        None,
    )


def test_scan_opens_no_file_and_leaks_no_name_or_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = tmp_path.resolve()
    ccb = base / 'repo' / '.ccb'
    codex_home = ccb / 'agents' / 'anna' / 'provider-state' / 'codex' / 'home'
    sessions = codex_home / 'sessions'
    sessions.mkdir(parents=True)
    with (sessions / SENTINEL_NAME).open('w', encoding='utf-8') as handle:
        handle.write(SENTINEL_BODY * 10)
    with (sessions / 'huge.jsonl').open('wb') as handle:
        handle.write(SENTINEL_BODY.encode('ascii'))
        handle.seek((1 << 30) - 1)
        handle.write(b'\0')
    with (codex_home / 'auth.json').open('w', encoding='utf-8') as handle:
        handle.write(SENTINEL_BODY)
    os.symlink(base / SENTINEL_NAME, ccb / 'link')

    def blocked(*_args, **_kwargs):
        raise AssertionError('the scan may only list directories and lstat entries')

    monkeypatch.setattr(builtins, 'open', blocked)
    real_open = os.open

    def directory_only(path, flags, **kwargs):
        assert flags & os.O_DIRECTORY and flags & os.O_NOFOLLOW
        assert not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)
        return real_open(path, flags, **kwargs)

    monkeypatch.setattr(os, 'open', directory_only)
    monkeypatch.setattr(os, 'readlink', blocked)

    report = scan_allocated(_project(('project', ccb)))

    text = json.dumps(report)
    for private in (SENTINEL_NAME, SENTINEL_BODY, str(base)):
        assert private not in text
    assert report['coverage'] == 'complete'
    link_bytes = (ccb / 'link').lstat().st_size
    secret_bytes = len(SENTINEL_BODY)
    session_bytes = len(SENTINEL_BODY) * 10 + (1 << 30)
    assert report['logical_bytes'] == session_bytes + secret_bytes + link_bytes
    assert report['file_count'] == 4
    assert report['by_class']['session']['logical_bytes'] == session_bytes
    assert report['by_class']['secret']['logical_bytes'] == secret_bytes
    assert report['by_class']['unknown']['logical_bytes'] == link_bytes


def test_scan_leaves_the_tree_untouched_and_creates_nothing(tmp_path: Path) -> None:
    base = tmp_path.resolve()
    ccb = _ccb(tmp_path)
    _write(ccb / 'ccbd' / 'state.json', 10)
    os.symlink('state.json', ccb / 'ccbd' / 'state-link')
    before = _snapshot(base)

    report = scan_allocated(_project(('project', ccb), ('runtime', base / 'absent' / '.ccb')))

    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {'root_missing': 1}
    assert _snapshot(base) == before
    assert not (base / 'absent').exists()


def test_identity_budget_caps_retained_hard_links_and_reports_partial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(disk, 'MAX_TRACKED_LINKS', 1)
    ccb = _ccb(tmp_path)
    (ccb / 'workspaces' / 'bruno').mkdir(parents=True)
    first = _write(ccb / 'workspaces' / 'anna' / 'a.bin', 4096)
    os.link(first, ccb / 'workspaces' / 'bruno' / 'a.bin')
    second = _write(ccb / 'workspaces' / 'anna' / 'b.bin', 8192)
    os.link(second, ccb / 'workspaces' / 'bruno' / 'b.bin')

    report = scan_allocated(_project(('project', ccb)))

    measured = report['allocated_bytes'] - report['directory_bytes']
    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {'identity_budget_exceeded': 2}
    assert report['file_count'] == 4
    assert report['logical_bytes'] == 2 * (4096 + 8192)
    assert measured in {_blocks(first), _blocks(second)}
    assert report['shared_bytes'] == measured


def test_directory_budget_stops_descent_when_identity_cannot_be_tracked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(disk, 'MAX_TRACKED_DIRECTORIES', 1)
    ccb = _ccb(tmp_path)
    _write(ccb / 'a' / 'x', 10)
    _write(ccb / 'b' / 'y', 20)

    report = scan_allocated(_project(('project', ccb)))

    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {'directory_budget_exceeded': 2}
    assert report['allocated_bytes'] == _blocks(ccb)
    assert report['file_count'] == 0


def test_depth_budget_caps_deep_traversal_and_reports_partial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(disk, 'MAX_DEPTH', 1)
    ccb = _ccb(tmp_path)
    _write(ccb / 'a' / 'shallow.txt', 10)
    _write(ccb / 'a' / 'b' / 'deep.txt', 20)

    report = scan_allocated(_project(('project', ccb)))

    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {'max_depth_exceeded': 1}
    assert report['file_count'] == 1
    assert report['logical_bytes'] == 10


def test_platform_without_st_blocks_reports_unsupported_and_null_allocated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ccb = _ccb(tmp_path)
    _write(ccb / 'workspaces' / 'anna' / 'out.bin', 1000)

    real_lstat = os.lstat
    real_scandir = os.scandir

    def strip_blocks(st: os.stat_result) -> SimpleNamespace:
        return SimpleNamespace(
            st_mode=st.st_mode,
            st_dev=st.st_dev,
            st_ino=st.st_ino,
            st_nlink=st.st_nlink,
            st_size=st.st_size,
        )

    class _NoBlocksEntry:
        def __init__(self, wrapped: os.DirEntry) -> None:
            self.name = wrapped.name
            self.path = wrapped.path
            self._wrapped = wrapped

        def stat(self, follow_symlinks: bool = True):
            return strip_blocks(self._wrapped.stat(follow_symlinks=follow_symlinks))

    class _NoBlocksScandir:
        def __init__(self, wrapped) -> None:
            self._wrapped = wrapped

        def __iter__(self):
            return self

        def __next__(self):
            return _NoBlocksEntry(next(self._wrapped))

        def close(self) -> None:
            self._wrapped.close()

    monkeypatch.setattr(disk, '_blocks_supported', lambda: False)
    monkeypatch.setattr(os, 'lstat', lambda path: strip_blocks(real_lstat(path)))
    monkeypatch.setattr(os, 'scandir', lambda path: _NoBlocksScandir(real_scandir(path)))

    report = scan_allocated(_project(('project', ccb)))

    assert report['coverage'] == 'unsupported'
    assert report['errors_by_reason'] == {'allocated_blocks_unsupported': 1}
    assert report['logical_bytes'] == 1000
    assert report['file_count'] == 1
    assert (report['allocated_bytes'], report['directory_bytes'], report['shared_bytes']) == (None, None, None)
    assert report['by_agent'] == {'anna': {'logical_bytes': 1000, 'allocated_bytes': None, 'file_count': 1}}
    assert report['by_class'] == {'workspace': {'logical_bytes': 1000, 'allocated_bytes': None, 'file_count': 1}}
    assert report['rebuildable_cache'] == []


def test_resolution_errors_are_carried_into_the_report_as_partial(tmp_path: Path) -> None:
    ccb = _ccb(tmp_path)
    _write(ccb / 'ccb.config', 10)

    report = scan_allocated(_project(('project', ccb), errors={'runtime_root_conflict': 1}))

    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {'runtime_root_conflict': 1}
    assert report['file_count'] == 1


@pytest.mark.parametrize(
    'project',
    (
        None,
        object(),
        SimpleNamespace(project_root=Path('/tmp'), roots=()),
        SimpleNamespace(project_root=Path('relative'), roots=(('project', Path('/tmp/.ccb')),)),
        SimpleNamespace(project_root=Path('/tmp'), roots=(('project', Path('relative/.ccb')),)),
        SimpleNamespace(project_root=Path('/tmp'), roots=(('project', Path('/tmp/a/../b/.ccb')),)),
        SimpleNamespace(project_root=Path('/tmp'), roots=(('project', 42),)),
        SimpleNamespace(project_root=Path('/tmp'), roots=(('project', Path('/tmp/.ccb')),), errors_by_reason='bad'),
    ),
)
def test_malformed_project_scope_is_rejected(project) -> None:
    with pytest.raises(ValueError, match='invalid_project_scope'):
        scan_allocated(project)


def test_name_only_classification_matches_v1_entries_and_never_resolves_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root = tmp_path.resolve() / 'repo'
    ccb = project_root / '.ccb'
    codex = ccb / 'agents' / 'a1' / 'provider-state' / 'codex' / 'home'
    claude = ccb / 'agents' / 'a2' / 'provider-state' / 'claude' / 'home'
    _write(codex / 'sessions' / '2026' / 's.jsonl', 10)
    _write(codex / 'auth.json', 10)
    _write(claude / '.local' / 'share' / 'claude' / 'versions' / '2.1.137' / 'claude', 10)
    (claude / '.local' / 'bin').mkdir(parents=True)
    os.symlink('../share/claude/versions/2.1.137/claude', claude / '.local' / 'bin' / 'claude')
    _write(ccb / 'provider-profiles' / 'a3' / 'codex' / 'config.toml', 10)
    _write(ccb / 'ccbd' / 'state.json', 10)
    _write(ccb / 'agents' / 'a4' / 'provider-state' / 'omp' / 'home' / '.omp' / 'agent' / 'sessions' / 'x.jsonl', 10)
    monkeypatch.setenv(RUST_STORAGE_SCAN_ENV, '0')
    monkeypatch.delenv(RUST_HELPER_BIN_ENV, raising=False)

    v1 = summarize_storage(PathLayout(project_root))
    version_relative = 'agents/a2/provider-state/claude/home/.local/share/claude/versions/2.1.137/claude'
    version_v1 = next(item for item in v1['entries'] if item['relative_path'] == version_relative)
    assert version_v1['is_active_version'] is True  # the v1 path still probes the link

    def forbidden(*_args, **_kwargs):
        raise AssertionError('name-only classification must not touch the filesystem')

    monkeypatch.setattr(Path, 'resolve', forbidden)

    for record in v1['entries']:
        entry = classify_relative_path(record['relative_path'], root_kind=record['root_kind'])
        assert (entry.storage_class.value, entry.provider, entry.agent) == (
            record['storage_class'],
            record['provider'],
            record['agent'],
        )
    version = classify_relative_path(version_relative)
    assert version.storage_class.value == 'rebuildable_cache'
    assert version.is_active_version is None
    assert version.reachable_from_current_symlink is None
    assert version.reason == 'claude_version_cache'
