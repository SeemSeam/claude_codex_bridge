from __future__ import annotations

import builtins
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import resource_usage
from resource_usage import disk
from resource_usage.disk import scan_allocated, scan_allocated_many

pytestmark = pytest.mark.skipif(
    not hasattr(os.stat_result, 'st_blocks') or not hasattr(os, 'symlink'),
    reason='allocated-block accounting needs POSIX lstat blocks and symlinks',
)

SENTINEL_NAME = 'credential-token-DO-NOT-LEAK.json'
SENTINEL_BODY = 'BEGIN-PRIVATE-KEY-SENTINEL-BODY'


def _project(*roots: tuple[str, Path], errors: dict[str, int] | None = None) -> SimpleNamespace:
    return SimpleNamespace(project_root=roots[0][1].parent, roots=roots, errors_by_reason=errors or {})


def _scope(
    projects: dict[str, SimpleNamespace],
    errors: dict[str, int] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(projects=projects, errors_by_reason=errors or {})


def _stub_global_roots(monkeypatch: pytest.MonkeyPatch, discover_fn) -> None:
    existing = sys.modules.get('resource_usage.global_roots')
    if existing is not None:
        monkeypatch.setattr(existing, 'discover_global_roots', discover_fn)
        return
    stub = SimpleNamespace(discover_global_roots=discover_fn)
    monkeypatch.setitem(sys.modules, 'resource_usage.global_roots', stub)
    monkeypatch.setattr(resource_usage, 'global_roots', stub, raising=False)


def _write(path: Path, size: int, text: str = 'x') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode('utf-8')
    if size == 0:
        path.write_bytes(b'')
    else:
        repeats = (size + len(data) - 1) // len(data)
        path.write_bytes((data * repeats)[:size])
    return path


def _blocks(path: Path) -> int:
    return path.lstat().st_blocks * 512


def _measure_many(*roots: Path) -> dict[str, int]:
    seen: set[tuple[int, int]] = set()
    total = {'logical_bytes': 0, 'allocated_bytes': 0, 'directory_bytes': 0, 'file_count': 0}

    def take(path: Path, *, directory: bool) -> None:
        st = path.lstat()
        key = (st.st_dev, st.st_ino)
        if key not in seen:
            seen.add(key)
            total['allocated_bytes'] += st.st_blocks * 512
            if directory:
                total['directory_bytes'] += st.st_blocks * 512
        if not directory:
            total['logical_bytes'] += st.st_size
            total['file_count'] += 1

    visited_dirs: set[tuple[int, int]] = set()
    for root in roots:
        root_st = root.lstat()
        root_id = (root_st.st_dev, root_st.st_ino)
        if root_id in visited_dirs:
            continue
        visited_dirs.add(root_id)
        take(root, directory=True)
        for current, dirnames, filenames in os.walk(root, followlinks=False):
            current_path = Path(current)
            next_dirs: list[str] = []
            for name in dirnames:
                candidate = current_path / name
                is_link = candidate.is_symlink()
                if is_link:
                    take(candidate, directory=False)
                    continue
                cand_st = candidate.lstat()
                cand_id = (cand_st.st_dev, cand_st.st_ino)
                if cand_id in visited_dirs:
                    continue
                visited_dirs.add(cand_id)
                take(candidate, directory=True)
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


class _Reversed:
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


def test_cache_rows_balance_across_owners_and_unsupported_blocks(tmp_path, monkeypatch):
    a, b = tmp_path / 'a/.ccb', tmp_path / 'b/.ccb'
    rel = 'agents/anna/provider-state/codex/home/.cache'
    first = _write(a / rel / 'a', 1024)
    second = _write(b / rel / 'b', 2048)
    shared = _write(a / rel / 'c', 4096)
    os.link(shared, b / rel / 'd')
    os.link(first, tmp_path / 'outside')
    mixed = _write(a / 'shared-cache/omp/one', 8192)
    os.link(mixed, a / rel / 'two')
    projects = {'project_1': _project(('project', a)), 'project_2': _project(('project', b))}
    report = scan_allocated_many(_scope(projects))
    backward = scan_allocated_many(_scope(dict(reversed(projects.items()))))
    rows = report['rebuildable_cache']
    assert rows == backward['rebuildable_cache']
    assert {k: sum(row[k] for row in rows) for k in ('logical_bytes', 'allocated_bytes', 'file_count')} == (
        report['by_class']['rebuildable_cache']
    )
    assert {(r['project'], r['agent'], r['provider']): r['allocated_bytes'] for r in rows} == {
        ('project_1', 'anna', 'codex'): _blocks(first),
        ('project_2', 'anna', 'codex'): _blocks(second),
        ('shared', None, 'codex'): _blocks(shared),
        ('project_1', None, None): _blocks(mixed),
        ('project_1', None, 'omp'): 0,
    }
    monkeypatch.setattr(disk, '_blocks_supported', lambda: False)
    unsupported = scan_allocated_many(_scope(projects))['rebuildable_cache']
    assert all(row['allocated_bytes'] is None for row in unsupported)
    assert sum(row['file_count'] for row in unsupported) == 6
    assert sum(row['logical_bytes'] for row in unsupported) == 27648


def test_multi_project_hard_links_move_to_shared_order_independently_without_global(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path.resolve()
    ccb_a = base / 'proj-a' / '.ccb'
    ccb_b = base / 'proj-b' / '.ccb'
    ccb_unscoped = base / 'proj-unscoped' / '.ccb'

    a_only = _write(ccb_a / 'workspaces' / 'anna' / 'a.bin', 3000)
    b_only = _write(ccb_b / 'workspaces' / 'anna' / 'b.bin', 2000)
    shared_src = _write(ccb_a / 'workspaces' / 'anna' / 'shared.bin', 5000)
    (ccb_b / 'workspaces' / 'anna').mkdir(parents=True, exist_ok=True)
    os.link(shared_src, ccb_b / 'workspaces' / 'anna' / 'shared.bin')
    os.link(shared_src, base / 'outside-link.bin')
    _write(ccb_unscoped / 'workspaces' / 'anna' / 'ignored.bin', 9000)

    def forbid_global():
        raise AssertionError('discover_global_roots must not be called when include_global is False')

    _stub_global_roots(monkeypatch, forbid_global)

    proj_a = _project(('project', ccb_a))
    proj_b = _project(('project', ccb_b))

    forward = scan_allocated_many(_scope({'project_1': proj_a, 'project_2': proj_b}))
    with monkeypatch.context() as patch:
        real_scandir = os.scandir
        patch.setattr(os, 'scandir', lambda path: _Reversed(real_scandir(path)))
        reversed_same_keys = scan_allocated_many(_scope({'project_2': proj_b, 'project_1': proj_a}))
    swapped_keys = scan_allocated_many(_scope({'project_1': proj_b, 'project_2': proj_a}))

    assert _stable(forward) == _stable(reversed_same_keys)
    expected = _measure_many(ccb_a, ccb_b)
    shared_alloc = _blocks(shared_src)

    assert forward['schema_version'] == 2
    assert forward['report'] == 'storage_allocated'
    assert forward['scope'] == 'projects'
    assert forward['coverage'] == 'complete'
    assert forward['errors_by_reason'] == {}
    assert forward['logical_bytes'] == expected['logical_bytes'] == 3000 + 2000 + 2 * 5000
    assert forward['file_count'] == expected['file_count'] == 4
    assert forward['directory_bytes'] == expected['directory_bytes']
    assert forward['allocated_bytes'] == expected['allocated_bytes']
    assert forward['shared_bytes'] == shared_alloc
    assert forward['by_global'] == {}
    assert forward['by_project'] == {
        'project_1': {'logical_bytes': 8000, 'allocated_bytes': _blocks(a_only), 'file_count': 2},
        'project_2': {'logical_bytes': 7000, 'allocated_bytes': _blocks(b_only), 'file_count': 2},
        'shared': {'logical_bytes': 0, 'allocated_bytes': shared_alloc, 'file_count': 0},
    }
    assert forward['by_agent'] == {
        'project_1:anna': {'logical_bytes': 8000, 'allocated_bytes': _blocks(a_only), 'file_count': 2},
        'project_2:anna': {'logical_bytes': 7000, 'allocated_bytes': _blocks(b_only), 'file_count': 2},
        'shared': {'logical_bytes': 0, 'allocated_bytes': shared_alloc, 'file_count': 0},
    }
    assert swapped_keys['by_project']['project_1'] == forward['by_project']['project_2']
    assert swapped_keys['by_project']['project_2'] == forward['by_project']['project_1']
    assert swapped_keys['by_project']['shared'] == forward['by_project']['shared']
    assert swapped_keys['allocated_bytes'] == forward['allocated_bytes']


def test_global_roots_global_only_and_cross_project_global_hard_links_are_order_independent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path.resolve()
    ccb_a = base / 'proj-a' / '.ccb'
    g_install = base / 'global' / 'install'
    g_cache = base / 'global' / 'cache'
    _write(base / 'ccb-backup' / 'unrelated.bin', 7777)

    p_priv = _write(ccb_a / 'ccb.config', 100)
    p_link = _write(ccb_a / 'agents' / 'anna' / 'provider-state' / 'codex' / 'home' / '.cache' / 'blob', 4096)
    g_install_priv = _write(g_install / 'agents' / 'fake' / 'provider-state' / 'codex' / 'home' / 'bin.dat', 1500)
    g_cross_src = _write(g_install / 'shared-global.bin', 3500)
    g_cache.mkdir(parents=True, exist_ok=True)
    os.link(p_link, g_cache / 'blob')
    os.link(g_cross_src, g_cache / 'shared-global.bin')

    roots_forward = {'install': g_install, 'xdg_cache': g_cache}
    roots_reverse = {'xdg_cache': g_cache, 'install': g_install}
    proj_a = _project(('project', ccb_a))

    _stub_global_roots(monkeypatch, lambda: (roots_forward, {}))
    forward = scan_allocated_many(_scope({'project_1': proj_a}), include_global=True)

    with monkeypatch.context() as patch:
        _stub_global_roots(patch, lambda: (roots_reverse, {}))
        real_scandir = os.scandir
        patch.setattr(os, 'scandir', lambda path: _Reversed(real_scandir(path)))
        backward = scan_allocated_many(_scope({'project_1': proj_a}), include_global=True)

    assert _stable(forward) == _stable(backward)
    expected = _measure_many(ccb_a, g_install, g_cache)
    p_link_alloc = _blocks(p_link)
    g_cross_alloc = _blocks(g_cross_src)

    assert forward['schema_version'] == 2
    assert forward['scope'] == 'projects'
    assert forward['coverage'] == 'complete'
    assert forward['allocated_bytes'] == expected['allocated_bytes']
    assert forward['directory_bytes'] == expected['directory_bytes']
    assert forward['logical_bytes'] == expected['logical_bytes']
    assert forward['file_count'] == expected['file_count'] == 6
    assert forward['shared_bytes'] == p_link_alloc + g_cross_alloc
    assert forward['by_project'] == {
        'global': {
            'logical_bytes': 1500 + 3500 + 4096 + 3500,
            'allocated_bytes': _blocks(g_install_priv) + g_cross_alloc,
            'file_count': 4,
        },
        'project_1': {
            'logical_bytes': 100 + 4096,
            'allocated_bytes': _blocks(p_priv),
            'file_count': 2,
        },
        'shared': {
            'logical_bytes': 0,
            'allocated_bytes': p_link_alloc,
            'file_count': 0,
        },
    }
    assert forward['by_global'] == {
        'install': {'logical_bytes': 1500 + 3500, 'allocated_bytes': _blocks(g_install_priv), 'file_count': 2},
        'xdg_cache': {'logical_bytes': 4096 + 3500, 'allocated_bytes': 0, 'file_count': 2},
        'shared': {'logical_bytes': 0, 'allocated_bytes': p_link_alloc + g_cross_alloc, 'file_count': 0},
    }
    assert set(forward['by_agent']) == {'project_1:anna', 'shared'}
    assert 'fake' not in forward['by_agent']
    assert set(forward['by_provider']) == {'codex', 'shared'}
    assert sum(item['allocated_bytes'] for item in forward['by_class'].values()) + forward['directory_bytes'] == (
        forward['allocated_bytes']
    )

    # Global-only invocation uses scope='global' and omits empty project/shared buckets in by_project.
    _stub_global_roots(monkeypatch, lambda: (roots_forward, {}))
    global_only_none = scan_allocated_many(None, include_global=True)
    global_only_empty = scan_allocated_many(_scope({}), include_global=True)
    assert _stable(global_only_none) == _stable(global_only_empty)
    assert global_only_none['schema_version'] == 2
    assert global_only_none['scope'] == 'global'
    assert global_only_none['coverage'] == 'complete'
    assert set(global_only_none['by_project']) == {'global'}
    assert global_only_none['by_global'] == {
        'install': {'logical_bytes': 1500 + 3500, 'allocated_bytes': _blocks(g_install_priv), 'file_count': 2},
        'xdg_cache': {'logical_bytes': 4096 + 3500, 'allocated_bytes': p_link_alloc, 'file_count': 2},
        'shared': {'logical_bytes': 0, 'allocated_bytes': g_cross_alloc, 'file_count': 0},
    }
    assert global_only_none['by_agent'] == {}
    assert global_only_none['by_provider'] == {}


def test_overlapping_and_nested_physical_directories_count_once_regardless_of_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path.resolve()

    # Nested: global xdg_state contains both project_1 relocated runtime and global xdg_cache.
    xdg_state = base / 'xdg' / 'state'
    nested_runtime = xdg_state / 'runtime' / 'p1'
    nested_cache = xdg_state / 'cache'
    ccb_a = base / 'proj-a' / '.ccb'

    state_file = _write(xdg_state / 'registry.json', 400)
    runtime_file = _write(nested_runtime / 'agents' / 'anna' / 'runtime.json', 600)
    cache_file = _write(nested_cache / 'pkg.tar', 800)
    proj_file = _write(ccb_a / 'ccb.config', 200)

    proj_a = _project(('project', ccb_a), ('runtime', nested_runtime))
    _stub_global_roots(monkeypatch, lambda: ({'xdg_state': xdg_state, 'xdg_cache': nested_cache}, {}))
    nested_fwd = scan_allocated_many(_scope({'project_1': proj_a}), include_global=True)

    with monkeypatch.context() as patch:
        _stub_global_roots(patch, lambda: ({'xdg_cache': nested_cache, 'xdg_state': xdg_state}, {}))
        real_scandir = os.scandir
        patch.setattr(os, 'scandir', lambda path: _Reversed(real_scandir(path)))
        proj_a_rev = _project(('runtime', nested_runtime), ('project', ccb_a))
        nested_rev = scan_allocated_many(_scope({'project_1': proj_a_rev}), include_global=True)

    assert _stable(nested_fwd) == _stable(nested_rev)
    expected_nested = _measure_many(ccb_a, xdg_state)
    assert nested_fwd['coverage'] == 'complete'
    assert nested_fwd['allocated_bytes'] == expected_nested['allocated_bytes']
    assert nested_fwd['directory_bytes'] == expected_nested['directory_bytes']
    assert nested_fwd['file_count'] == 4
    assert nested_fwd['shared_bytes'] == 0
    assert nested_fwd['by_project'] == {
        'global': {
            'logical_bytes': 1200,
            'allocated_bytes': _blocks(state_file) + _blocks(cache_file),
            'file_count': 2,
        },
        'project_1': {
            'logical_bytes': 800,
            'allocated_bytes': _blocks(proj_file) + _blocks(runtime_file),
            'file_count': 2,
        },
    }
    assert nested_fwd['by_global'] == {
        'xdg_cache': {'logical_bytes': 800, 'allocated_bytes': _blocks(cache_file), 'file_count': 1},
        'xdg_state': {'logical_bytes': 400, 'allocated_bytes': _blocks(state_file), 'file_count': 1},
    }

    # Identical physical root claimed by two different projects + hard link into project_2's own root.
    shared_dir = base / 'shared-runtime'
    ccb_b = base / 'proj-b' / '.ccb'
    shared_only = _write(shared_dir / 'ccbd' / 'state.json', 500)
    shared_linked = _write(shared_dir / 'workspaces' / 'anna' / 'linked.bin', 2500)
    (ccb_b / 'workspaces' / 'anna').mkdir(parents=True, exist_ok=True)
    os.link(shared_linked, ccb_b / 'workspaces' / 'anna' / 'linked.bin')

    p1 = _project(('runtime', shared_dir))
    p2 = _project(('project', ccb_b), ('runtime', shared_dir))
    same_fwd = scan_allocated_many(_scope({'project_1': p1, 'project_2': p2}))
    with monkeypatch.context() as patch:
        real_scandir = os.scandir
        patch.setattr(os, 'scandir', lambda path: _Reversed(real_scandir(path)))
        same_rev = scan_allocated_many(_scope({'project_2': p2, 'project_1': p1}))

    assert _stable(same_fwd) == _stable(same_rev)
    expected_same = _measure_many(shared_dir, ccb_b)
    assert same_fwd['allocated_bytes'] == expected_same['allocated_bytes']
    assert same_fwd['directory_bytes'] == expected_same['directory_bytes']
    assert same_fwd['file_count'] == 3
    assert same_fwd['logical_bytes'] == 500 + 2 * 2500
    assert same_fwd['shared_bytes'] == _blocks(shared_only) + _blocks(shared_linked)
    assert same_fwd['by_project'] == {
        'project_2': {'logical_bytes': 2500, 'allocated_bytes': 0, 'file_count': 1},
        'shared': {
            'logical_bytes': 3000,
            'allocated_bytes': _blocks(shared_only) + _blocks(shared_linked),
            'file_count': 2,
        },
    }

    # Identical physical root claimed by two global categories maps to by_global['shared'] and by_project['global'].
    same_global = base / 'same-global'
    same_global_file = _write(same_global / 'pack.bin', 1200)
    _stub_global_roots(monkeypatch, lambda: ({'install': same_global, 'xdg_cache': same_global}, {}))
    g_fwd = scan_allocated_many(None, include_global=True)
    _stub_global_roots(monkeypatch, lambda: ({'xdg_cache': same_global, 'install': same_global}, {}))
    g_rev = scan_allocated_many(None, include_global=True)
    assert _stable(g_fwd) == _stable(g_rev)
    assert g_fwd['by_project'] == {
        'global': {'logical_bytes': 1200, 'allocated_bytes': _blocks(same_global_file), 'file_count': 1},
    }
    assert g_fwd['by_global'] == {
        'shared': {'logical_bytes': 1200, 'allocated_bytes': _blocks(same_global_file), 'file_count': 1},
    }
    assert g_fwd['shared_bytes'] == _blocks(same_global_file)


def test_empty_scanned_project_is_distinct_from_unavailable(tmp_path: Path) -> None:
    root = tmp_path.resolve() / '.ccb'
    root.mkdir()
    scope = _scope({'project_1': _project(('project', root)),
                    'project_2': _project(('project', root / 'missing'))})
    result = scan_allocated_many(scope)
    assert result['coverage'] == 'partial'
    assert result['by_project'] == {'project_1': {'logical_bytes': 0, 'allocated_bytes': 0, 'file_count': 0}}


def test_missing_symlink_and_scope_errors_report_partial_without_leaks_or_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path.resolve()
    ccb_a = base / 'proj-a' / '.ccb'
    sessions = ccb_a / 'agents' / 'anna' / 'provider-state' / 'codex' / 'home' / 'sessions'
    sessions.mkdir(parents=True)
    (sessions / SENTINEL_NAME).write_text(SENTINEL_BODY * 4, encoding='utf-8')
    os.symlink(base / SENTINEL_NAME, ccb_a / 'dangling-sentinel')

    linked_root = base / 'linked.ccb'
    os.symlink(ccb_a, linked_root)
    g_valid = base / 'global' / 'ok'
    _write(g_valid / 'manifest.json', 64)

    before = _snapshot(base)

    def blocked(*_args, **_kwargs):
        raise AssertionError('multi-project scan must not open file bodies or read symlinks')

    real_open = os.open

    def directory_only(path, flags, **kwargs):
        assert flags & os.O_DIRECTORY and flags & os.O_NOFOLLOW
        assert not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)
        return real_open(path, flags, **kwargs)

    _stub_global_roots(
        monkeypatch,
        lambda: (
            {'install': g_valid, 'xdg_cache': base / 'missing-global'},
            {'global_root_via_symlink': 1},
        ),
    )
    monkeypatch.setattr(builtins, 'open', blocked)
    monkeypatch.setattr(os, 'open', directory_only)
    monkeypatch.setattr(os, 'readlink', blocked)

    p1 = _project(('project', ccb_a))
    p2 = _project(('project', base / 'missing-proj' / '.ccb'), ('runtime', linked_root), errors={'runtime_root_conflict': 1})
    report = scan_allocated_many(
        _scope({'project_1': p1, 'project_2': p2}, errors={'project_id_conflict': 1}),
        include_global=True,
    )

    serialized = json.dumps(report)
    for private in (SENTINEL_NAME, SENTINEL_BODY, str(base), 'proj-a', 'missing-proj', 'missing-global'):
        assert private not in serialized

    assert report['coverage'] == 'partial'
    assert report['errors_by_reason'] == {
        'global_root_via_symlink': 1,
        'project_id_conflict': 1,
        'root_missing': 2,
        'root_via_symlink': 1,
        'runtime_root_conflict': 1,
    }
    assert set(report['by_project']) == {'global', 'project_1'}
    assert 'project_2' not in report['by_project']
    assert set(report['by_global']) == {'install'}
    assert _snapshot(base) == before

    # When zero roots can be scanned, totals stay null instead of fabricating 0.
    empty_failed = scan_allocated_many(_scope({}, errors={'project_anchor_not_found': 2}))
    assert empty_failed['schema_version'] == 2
    assert empty_failed['scope'] == 'projects'
    assert empty_failed['coverage'] == 'partial'
    assert empty_failed['errors_by_reason'] == {'project_anchor_not_found': 2}
    assert (
        empty_failed['logical_bytes'],
        empty_failed['allocated_bytes'],
        empty_failed['directory_bytes'],
        empty_failed['shared_bytes'],
        empty_failed['file_count'],
    ) == (None, None, None, None, None)
    assert empty_failed['by_project'] == {}
    assert empty_failed['by_global'] == {}

    _stub_global_roots(monkeypatch, lambda: ({'install': base / 'absent-global'}, {}))
    missing_global_only = scan_allocated_many(None, include_global=True)
    assert missing_global_only['scope'] == 'global'
    assert missing_global_only['coverage'] == 'partial'
    assert missing_global_only['errors_by_reason'] == {'root_missing': 1}
    assert missing_global_only['allocated_bytes'] is None
    assert missing_global_only['logical_bytes'] is None


def test_budgets_and_zero_per_file_state_for_single_link_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path.resolve()
    ccb_a = base / 'proj-a' / '.ccb'
    ccb_b = base / 'proj-b' / '.ccb'
    g_cache = base / 'global' / 'cache'

    for index in range(25):
        _write(ccb_a / 'workspaces' / 'anna' / f'a-{index}.bin', 100)
        _write(ccb_b / 'workspaces' / 'bruno' / f'b-{index}.bin', 100)
        _write(g_cache / f'g-{index}.bin', 100)

    captured_scans: list[disk._Scan] = []
    real_scan_cls = disk._Scan

    class _TrackedScan(real_scan_cls):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            captured_scans.append(self)

    _stub_global_roots(monkeypatch, lambda: ({'xdg_cache': g_cache}, {}))
    with monkeypatch.context() as patch:
        patch.setattr(disk, '_Scan', _TrackedScan)
        report = scan_allocated_many(
            _scope({'project_1': _project(('project', ccb_a)), 'project_2': _project(('project', ccb_b))}),
            include_global=True,
        )

    assert report['coverage'] == 'complete'
    assert report['file_count'] == 75
    assert len(captured_scans) == 1
    assert captured_scans[0].links == {}

    # Shared hard-link identity budget across projects + global.
    first = _write(ccb_a / 'workspaces' / 'anna' / 'link1.bin', 4096)
    second = _write(ccb_a / 'workspaces' / 'anna' / 'link2.bin', 8192)
    os.link(first, ccb_b / 'workspaces' / 'bruno' / 'link1.bin')
    os.link(second, g_cache / 'link2.bin')

    with monkeypatch.context() as patch:
        patch.setattr(disk, 'MAX_TRACKED_LINKS', 1)
        capped_links = scan_allocated_many(
            _scope({'project_1': _project(('project', ccb_a)), 'project_2': _project(('project', ccb_b))}),
            include_global=True,
        )
    assert capped_links['coverage'] == 'partial'
    assert capped_links['errors_by_reason'] == {'identity_budget_exceeded': 2}

    # Shared directory budget and agent budget across projects.
    with monkeypatch.context() as patch:
        patch.setattr(disk, 'MAX_TRACKED_DIRECTORIES', 1)
        capped_dirs = scan_allocated_many(
            _scope({'project_1': _project(('project', ccb_a)), 'project_2': _project(('project', ccb_b))}),
        )
    assert capped_dirs['coverage'] == 'partial'
    assert capped_dirs['errors_by_reason']['directory_budget_exceeded'] >= 1

    with monkeypatch.context() as patch:
        patch.setattr(disk, 'MAX_AGENT_BUCKETS', 1)
        capped_agents = scan_allocated_many(
            _scope({'project_1': _project(('project', ccb_a)), 'project_2': _project(('project', ccb_b))}),
        )
    assert capped_agents['coverage'] == 'partial'
    assert capped_agents['errors_by_reason']['agent_budget_exceeded'] >= 1
    assert len(set(capped_agents['by_agent']) - {'shared'}) == 1

    _write(ccb_a / 'deep' / 'nest' / 'leaf.txt', 16)
    with monkeypatch.context() as patch:
        patch.setattr(disk, 'MAX_DEPTH', 1)
        capped_depth = scan_allocated_many(
            _scope({'project_1': _project(('project', ccb_a)), 'project_2': _project(('project', ccb_b))}),
        )
    assert capped_depth['coverage'] == 'partial'
    assert capped_depth['errors_by_reason']['max_depth_exceeded'] >= 1


def test_unsupported_blocks_malformed_inputs_and_v1_single_project_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = tmp_path.resolve()
    ccb_a = base / 'proj-a' / '.ccb'
    ccb_b = base / 'proj-b' / '.ccb'
    shared = _write(ccb_a / 'workspaces' / 'anna' / 'out.bin', 1000)
    (ccb_b / 'workspaces' / 'anna').mkdir(parents=True, exist_ok=True)
    os.link(shared, ccb_b / 'workspaces' / 'anna' / 'out.bin')

    # Single-project v1 interface and schema remain unchanged.
    v1 = scan_allocated(_project(('project', ccb_a)))
    assert v1['schema_version'] == 1
    assert v1['scope'] == 'project'
    assert 'by_project' not in v1
    assert 'by_global' not in v1

    # Unsupported st_blocks degrades cleanly with null allocated fields and no empty shared bucket.
    with monkeypatch.context() as patch:
        patch.setattr(disk, '_blocks_supported', lambda: False)
        unsupported = scan_allocated_many(
            _scope({'project_1': _project(('project', ccb_a)), 'project_2': _project(('project', ccb_b))}),
        )
    assert unsupported['schema_version'] == 2
    assert unsupported['coverage'] == 'unsupported'
    assert unsupported['errors_by_reason'] == {'allocated_blocks_unsupported': 1}
    assert unsupported['logical_bytes'] == 2000
    assert unsupported['file_count'] == 2
    assert (unsupported['allocated_bytes'], unsupported['directory_bytes'], unsupported['shared_bytes']) == (
        None,
        None,
        None,
    )
    assert unsupported['by_project'] == {
        'project_1': {'logical_bytes': 1000, 'allocated_bytes': None, 'file_count': 1},
        'project_2': {'logical_bytes': 1000, 'allocated_bytes': None, 'file_count': 1},
    }

    # Malformed multi-project scopes and global root results are rejected with sanitized ValueErrors.
    for bad_scope in (
        None,
        object(),
        SimpleNamespace(projects='bad', errors_by_reason={}),
        _scope({}),
        _scope({'shared': _project(('project', ccb_a))}),
        _scope({'global': _project(('project', ccb_a))}),
        _scope({'/tmp/leak': _project(('project', ccb_a))}),
    ):
        with pytest.raises(ValueError, match='invalid_project_scope'):
            scan_allocated_many(bad_scope, include_global=False)

    for bad_global in (
        'not-a-pair',
        ({'shared': ccb_a}, {}),
        ({'/tmp/leak': ccb_a}, {}),
        ({'install': Path('relative/path')}, {}),
        ({'install': ccb_a}, 'bad-errors'),
    ):
        _stub_global_roots(monkeypatch, lambda result=bad_global: result)
        with pytest.raises(ValueError, match='invalid_global_roots'):
            scan_allocated_many(None, include_global=True)
