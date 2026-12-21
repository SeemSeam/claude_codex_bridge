from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import time
from types import SimpleNamespace

import pytest

from cli.services import cleanup as cleanup_service
from cli.services.cleanup import cleanup_project_storage
from project.identity_store import (
    PROJECT_IDENTITY_FILENAME,
    PROJECT_IDENTITY_RECORD_TYPE,
    PROJECT_IDENTITY_SCHEMA_VERSION,
)
from project.ids import compute_project_id
from resource_usage import cleanup_preview
from resource_usage.cleanup_preview import (
    CLEANUP_CATEGORIES,
    PREVIEW_ERROR_CODES,
    SKIP_REASON_CODES,
    preview_cleanup,
)
from resource_usage.discovery import ResourceProject, resolve_project
import storage.path_helpers as path_helpers
from storage.paths import PathLayout

pytestmark = pytest.mark.skipif(
    not hasattr(os.stat_result, 'st_blocks') or not hasattr(os, 'symlink'),
    reason='cleanup preview block and symlink tests require POSIX lstat blocks and symlinks',
)

_PROJECT_ID_A = 'a' * 64
_SENTINEL_NAME = 'secret-credential-DO-NOT-LEAK.sqlite'
_SENTINEL_BODY = 'PRIVATE-TOKEN-SENTINEL-DO-NOT-EMIT'


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in (
        'CCB_RUNTIME_STATE_HOME',
        'XDG_STATE_HOME',
        'XDG_CACHE_HOME',
        'WSL_INTEROP',
        'WSL_DISTRO_NAME',
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'xdg-cache'))
    monkeypatch.setattr(path_helpers, 'is_wsl', lambda: False)
    monkeypatch.setattr(path_helpers, '_account_home_dir', lambda: tmp_path / '.account-home')


def _write_bytes(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _write_text(path: Path, text: str) -> Path:
    return _write_bytes(path, text.encode('utf-8'))


def _write_sized(path: Path, size: int, fill: bytes = b'x') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if size == 0:
        path.write_bytes(b'')
    else:
        repeats = (size + len(fill) - 1) // len(fill)
        path.write_bytes((fill * repeats)[:size])
    return path


def _write_identity(
    project_root: Path,
    *,
    project_id: str = _PROJECT_ID_A,
    project_slug: str = 'demo-aaaaaaaa',
) -> Path:
    resolved_root = project_root.resolve()
    path = resolved_root / '.ccb' / PROJECT_IDENTITY_FILENAME
    _write_text(
        path,
        json.dumps(
            {
                'schema_version': PROJECT_IDENTITY_SCHEMA_VERSION,
                'record_type': PROJECT_IDENTITY_RECORD_TYPE,
                'project_id': project_id,
                'project_slug': project_slug,
                'created_at': '2026-12-01T00:00:00Z',
                'bound_root': str(resolved_root),
                'binding_epoch': 1,
                'identity_origin': 'new-random',
                'last_bound_at': '2026-12-01T00:00:00Z',
                'legacy_project_ids': [],
            }
        ),
    )
    return path


def _make_trusted_project(tmp_path: Path, name: str = 'repo') -> tuple[Path, ResourceProject]:
    project_root = (tmp_path / name).resolve()
    (project_root / '.ccb').mkdir(parents=True, exist_ok=True)
    _write_identity(project_root)
    project = resolve_project(project_root)
    assert project.trusted is True
    return project_root, project


def _tree_snapshot(root: Path) -> list[tuple[object, ...]]:
    rows: list[tuple[object, ...]] = []
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        for name in sorted([*dirnames, *filenames]):
            path = Path(current) / name
            st = path.lstat()
            digest = ''
            if stat.S_ISREG(st.st_mode):
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            rows.append((path.relative_to(root).as_posix(), st.st_mode, st.st_size, st.st_mtime_ns, st.st_ino, digest))
    return sorted(rows)


def _blocks(path: Path) -> int:
    return path.lstat().st_blocks * 512


def _stopped_inspection() -> SimpleNamespace:
    return SimpleNamespace(
        phase='unmounted',
        desired_state='stopped',
        pid_alive=False,
        socket_connectable=False,
    )


def _cleanup_context(project_root: Path) -> SimpleNamespace:
    layout = PathLayout(project_root)
    return SimpleNamespace(
        paths=layout,
        project=SimpleNamespace(project_root=project_root, project_id=compute_project_id(project_root)),
    )


class _FakeEntry:
    def __init__(self, path: Path, *, mode: int, dev: int, ino: int, nlink: int = 1, size: int = 4096, blocks: int = 8) -> None:
        self.path = str(path)
        self.name = path.name
        self._stat = SimpleNamespace(
            st_mode=mode,
            st_dev=dev,
            st_ino=ino,
            st_nlink=nlink,
            st_size=size,
            st_blocks=blocks,
        )

    def stat(self, follow_symlinks: bool = True):
        return self._stat


class _InjectEntries:
    def __init__(self, real_iter, extra: list[_FakeEntry]) -> None:
        self._real = real_iter
        self._extra = list(extra)

    def __iter__(self):
        return self

    def __next__(self):
        if self._extra:
            return self._extra.pop(0)
        return next(self._real)

    def close(self) -> None:
        self._real.close()


class _VanishEntry:
    def __init__(self, real_iter, victim: Path) -> None:
        self._real = real_iter
        self._victim = victim

    def __iter__(self):
        return self

    def __next__(self):
        entry = next(self._real)
        if entry.name == self._victim.name and self._victim.exists():
            self._victim.unlink()
        return entry

    def close(self) -> None:
        self._real.close()


def test_preview_selects_only_allowed_items_is_readonly_and_matches_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root, project = _make_trusted_project(tmp_path)
    ccb = project.ccb_dir
    monkeypatch.setattr(cleanup_preview, 'cleanup_blockers', lambda _project: {})

    # 1. Claude versions: keep current (2.1.137) + rollback (2.1.133) + non-version file; prune 2.1.132.
    claude_home = ccb / 'agents' / 'alpha-agent' / 'provider-state' / 'claude' / 'home'
    versions = claude_home / '.local' / 'share' / 'claude' / 'versions'
    old_ver = _write_sized(versions / '2.1.132' / 'claude', 4096)
    rollback_ver = _write_sized(versions / '2.1.133' / 'claude', 4096)
    current_ver = _write_sized(versions / '2.1.137' / 'claude', 4096)
    unknown_ver_file = _write_text(versions / 'README.txt', 'keep')
    (claude_home / '.local' / 'bin').mkdir(parents=True, exist_ok=True)
    os.symlink('../share/claude/versions/2.1.137/claude', claude_home / '.local' / 'bin' / 'claude')

    # 2. Claude rebuildable caches vs protected session/auth/plugin files.
    claude_cache_files = [
        _write_sized(claude_home / '.cache' / 'claude' / 'blob', 2048),
        _write_sized(claude_home / '.npm' / '_logs' / 'debug.log', 1024),
        _write_sized(claude_home / '.claude' / 'cache' / 'entry', 512),
        _write_sized(claude_home / '.claude' / 'telemetry' / 'event', 512),
        _write_sized(claude_home / '.claude' / 'paste-cache' / 'paste', 512),
        _write_sized(claude_home / '.claude' / 'plugins' / 'marketplaces' / 'idx.json', 512),
    ]
    protected_files = [
        _write_text(claude_home / '.claude' / 'projects' / 'session.jsonl', _SENTINEL_BODY),
        _write_text(claude_home / '.claude' / _SENTINEL_NAME, _SENTINEL_BODY),
        _write_text(claude_home / '.claude' / f'{_SENTINEL_NAME}-wal', _SENTINEL_BODY),
        _write_text(claude_home / '.claude' / 'plugins' / 'custom-plugin' / 'main.js', 'keep'),
        _write_text(ccb / 'workspaces' / 'alpha-agent' / 'tmp' / 'experiment.bin', 'workspace-data'),
        _write_text(ccb / 'ccb_memory.md', 'project memory'),
        _write_text(ccb / 'shared-cache' / 'codex' / 'keep.bin', 'active-codex-cache'),
        _write_text(ccb / 'recovery-backup' / 'state.bak', 'backup'),
    ]

    # 3. Gemini rebuildable caches vs protected .gemini/tmp.
    gemini_home = ccb / 'agents' / 'beta-agent' / 'provider-state' / 'gemini' / 'home'
    gemini_cache_files = [
        _write_sized(gemini_home / '.npm' / '_cacache' / 'blob', 3072),
        _write_sized(gemini_home / '.cache' / 'node-gyp' / 'hdr', 1024),
        _write_sized(gemini_home / '.cache' / 'vscode-ripgrep' / 'rg', 1024),
    ]
    protected_files.append(_write_text(gemini_home / '.gemini' / 'tmp' / 'session.json', _SENTINEL_BODY))

    # 4. In-project retired shared-cache/gemini (eligible) vs external XDG legacy cache (MUST NOT access).
    shared_gemini_file = _write_sized(ccb / 'shared-cache' / 'gemini' / 'blob', 2048)
    external_legacy = Path(os.environ['XDG_CACHE_HOME']) / 'ccb' / 'projects' / _PROJECT_ID_A[:16] / 'provider-cache' / 'gemini'
    external_legacy_file = _write_sized(external_legacy / 'external-blob', 8192)
    outside_sentinel = _write_text(tmp_path / 'outside-sentinel.txt', _SENTINEL_BODY)

    # 5. Pane crash logs: 52 recent + 1 expired (>7 days) with sibling .reason.json + unrelated log.
    runtime_dir = ccb / 'agents' / 'alpha-agent' / 'provider-runtime' / 'codex'
    runtime_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    recent_logs: list[Path] = []
    for index in range(52):
        log = _write_text(runtime_dir / f'pane-crash-{index:04d}.log', f'crash {index}\n')
        reason = _write_text(runtime_dir / f'pane-crash-{index:04d}.reason.json', '{"reason":"x"}\n')
        ts = now - 600 + index
        os.utime(log, (ts, ts))
        os.utime(reason, (ts, ts))
        recent_logs.append(log)
    expired_log = _write_text(runtime_dir / 'pane-crash-expired.log', 'old crash\n')
    expired_reason = _write_text(runtime_dir / 'pane-crash-expired.reason.json', '{"reason":"old"}\n')
    old_ts = now - (9 * 24 * 60 * 60)
    os.utime(expired_log, (old_ts, old_ts))
    os.utime(expired_reason, (old_ts, old_ts))
    protected_files.append(_write_text(runtime_dir / 'unrelated.log', 'keep'))

    before_project = _tree_snapshot(project_root)
    before_external = _tree_snapshot(external_legacy)
    before_sentinel = outside_sentinel.read_bytes()

    # Ensure preview never invokes destructive ops or file locks.
    with monkeypatch.context() as guard:
        guard.setattr(shutil, 'rmtree', lambda *_a, **_k: (_ for _ in ()).throw(AssertionError('rmtree called')))
        guard.setattr(os, 'unlink', lambda *_a, **_k: (_ for _ in ()).throw(AssertionError('unlink called')))
        guard.setattr(cleanup_service, 'file_lock', lambda *_a, **_k: (_ for _ in ()).throw(AssertionError('lock called')))
        report = preview_cleanup(project)

    assert _tree_snapshot(project_root) == before_project
    assert _tree_snapshot(external_legacy) == before_external
    assert outside_sentinel.read_bytes() == before_sentinel
    assert not (ccb / 'ccbd' / 'startup.lock').exists()

    # Exact schema and static allowlist guarantees.
    assert report['schema_version'] == 1
    assert report['report'] == 'cleanup_preview'
    assert report['scope'] == 'project'
    assert report['coverage'] == 'complete'
    assert report['blocked'] is False
    assert report['errors_by_reason'] == {}
    assert report['skipped_by_reason'] == {}
    assert set(report['by_category']) <= CLEANUP_CATEGORIES

    pruned_crash_files = [
        recent_logs[0],
        recent_logs[0].with_suffix('.reason.json'),
        recent_logs[1],
        recent_logs[1].with_suffix('.reason.json'),
        expired_log,
        expired_reason,
    ]
    expected_categories = {
        'claude_version_cache': (1, [old_ver]),
        'claude_tool_cache': (6, claude_cache_files),
        'gemini_tool_cache': (3, gemini_cache_files),
        'legacy_project_cache': (1, [shared_gemini_file]),
        'pane_crash_log': (6, pruned_crash_files),
    }
    assert set(report['by_category']) == set(expected_categories)
    for key, (count, files) in expected_categories.items():
        bucket = report['by_category'][key]
        assert bucket['candidate_count'] == count
        assert bucket['logical_bytes'] == sum(f.lstat().st_size for f in files)
        assert bucket['estimated_reclaimable_bytes'] == sum(_blocks(f) for f in files)

    assert report['candidate_count'] == sum(count for count, _ in expected_categories.values()) == 17
    all_expected_files = [f for _, files in expected_categories.values() for f in files]
    assert report['logical_bytes'] == sum(f.lstat().st_size for f in all_expected_files)
    assert report['estimated_reclaimable_bytes'] == sum(_blocks(f) for f in all_expected_files)

    # Privacy check: no paths, IDs, agent names, or sentinel contents in serialized output.
    serialized = json.dumps(report, sort_keys=True)
    for forbidden in (
        str(project_root),
        _PROJECT_ID_A,
        'alpha-agent',
        'beta-agent',
        _SENTINEL_NAME,
        _SENTINEL_BODY,
        '2.1.132',
        'pane-crash-expired',
        str(external_legacy),
    ):
        assert forbidden not in serialized

    # Execution parity on the same in-project tree (remove external XDG cache first so both scopes match).
    shutil.rmtree(external_legacy)
    monkeypatch.setattr(cleanup_service, 'inspect_daemon', lambda _ctx: (None, None, _stopped_inspection()))
    protected_hashes = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in [*protected_files, rollback_ver, current_ver, unknown_ver_file]}

    summary = cleanup_project_storage(_cleanup_context(project_root), SimpleNamespace())
    assert summary.status == 'ok'
    assert summary.deleted_count == report['candidate_count']
    assert summary.skipped_count == 0
    for p, digest in protected_hashes.items():
        assert p.is_file()
        assert hashlib.sha256(p.read_bytes()).hexdigest() == digest

    after = preview_cleanup(project)
    assert after['blocked'] is False
    assert after['coverage'] == 'complete'
    assert after['candidate_count'] == 0
    assert after['logical_bytes'] == 0
    assert after['estimated_reclaimable_bytes'] == 0
    assert after['by_category'] == {}


def test_preview_plans_in_project_legacy_claude_link_and_shared_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root, project = _make_trusted_project(tmp_path)
    ccb = project.ccb_dir
    monkeypatch.setattr(cleanup_preview, 'cleanup_blockers', lambda _project: {})

    shared_versions = ccb / 'shared-cache' / 'claude' / 'versions'
    shared_bin = _write_sized(shared_versions / '2.1.139', 4096)
    claude_home = ccb / 'agents' / 'a1' / 'provider-state' / 'claude' / 'home'
    versions_link = claude_home / '.local' / 'share' / 'claude' / 'versions'
    versions_link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(shared_versions, versions_link)
    exec_link = claude_home / '.local' / 'bin' / 'claude'
    exec_link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(shared_versions / '2.1.139', exec_link)
    marker = Path(f'{versions_link}.ccb-projection.json')
    _write_text(
        marker,
        json.dumps(
            {
                'record_type': 'ccb_projected_asset',
                'label': 'claude-binary-versions',
                'source': str(shared_versions),
            }
        ),
    )

    before = _tree_snapshot(project_root)
    report = preview_cleanup(project)

    assert _tree_snapshot(project_root) == before
    assert report['blocked'] is False
    assert report['coverage'] == 'complete'
    assert report['skipped_by_reason'] == {}
    assert set(report['by_category']) == {'legacy_claude_cache_link', 'legacy_project_cache'}
    assert report['by_category']['legacy_claude_cache_link']['candidate_count'] == 1
    assert report['by_category']['legacy_claude_cache_link']['logical_bytes'] == (
        versions_link.lstat().st_size + exec_link.lstat().st_size + marker.lstat().st_size
    )
    assert report['by_category']['legacy_project_cache']['candidate_count'] == 1
    assert report['by_category']['legacy_project_cache']['logical_bytes'] == shared_bin.lstat().st_size
    assert report['by_category']['legacy_project_cache']['estimated_reclaimable_bytes'] == _blocks(shared_bin)


def test_preview_does_not_open_multi_linked_projection_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root, project = _make_trusted_project(tmp_path)
    ccb = project.ccb_dir
    monkeypatch.setattr(cleanup_preview, 'cleanup_blockers', lambda _project: {})

    shared_versions = ccb / 'shared-cache' / 'claude' / 'versions'
    _write_sized(shared_versions / '2.1.139', 4096)
    claude_home = ccb / 'agents' / 'a1' / 'provider-state' / 'claude' / 'home'
    versions_link = claude_home / '.local' / 'share' / 'claude' / 'versions'
    versions_link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(shared_versions, versions_link)
    marker = Path(f'{versions_link}.ccb-projection.json')
    _write_text(
        marker,
        json.dumps(
            {
                'record_type': 'ccb_projected_asset',
                'label': 'claude-binary-versions',
                'source': str(shared_versions),
            }
        ),
    )
    outside_link = tmp_path / 'outside-hardlink-marker.json'
    os.link(marker, outside_link)

    opened_paths: list[str] = []
    real_open = os.open

    def spy_open(path, flags, *args, **kwargs):
        opened_paths.append(os.fspath(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, 'open', spy_open)
    report = preview_cleanup(project)

    assert str(marker) not in opened_paths
    assert report['blocked'] is False
    assert report['coverage'] == 'complete'
    assert report['by_category']['legacy_claude_cache_link']['logical_bytes'] == versions_link.lstat().st_size


def test_preview_skips_symlinks_and_unresolved_versions_without_following_external_targets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, project = _make_trusted_project(tmp_path)
    ccb = project.ccb_dir
    monkeypatch.setattr(cleanup_preview, 'cleanup_blockers', lambda _project: {})

    external = (tmp_path / 'outside-zone').resolve()
    _write_text(external / 'versions' / '2.1.137' / 'claude', 'external')
    _write_text(external / 'npm' / '_cacache' / 'blob', 'external')
    _write_text(external / 'cache-target' / 'secret', 'external')

    # Agent 1: versions dir is symlink to outside.
    h1 = ccb / 'agents' / 'a1' / 'provider-state' / 'claude' / 'home'
    (h1 / '.local' / 'share' / 'claude').mkdir(parents=True, exist_ok=True)
    os.symlink(external / 'versions', h1 / '.local' / 'share' / 'claude' / 'versions')

    # Agent 2: real versions dir, but .local/bin/claude symlink escapes outside.
    h2 = ccb / 'agents' / 'a2' / 'provider-state' / 'claude' / 'home'
    v2 = h2 / '.local' / 'share' / 'claude' / 'versions'
    _write_sized(v2 / '2.1.132' / 'claude', 1024)
    _write_sized(v2 / '2.1.133' / 'claude', 1024)
    _write_sized(v2 / '2.1.137' / 'claude', 1024)
    (h2 / '.local' / 'bin').mkdir(parents=True, exist_ok=True)
    os.symlink(external / 'versions' / '2.1.137' / 'claude', h2 / '.local' / 'bin' / 'claude')

    # Agent 3: intermediate .npm symlink (path_out_of_bounds) + leaf cache symlink (symlink_not_removed).
    g3 = ccb / 'agents' / 'a3' / 'provider-state' / 'gemini' / 'home'
    g3.mkdir(parents=True, exist_ok=True)
    os.symlink(external / 'npm', g3 / '.npm')
    c3 = ccb / 'agents' / 'a3' / 'provider-state' / 'claude' / 'home'
    (c3 / '.cache').mkdir(parents=True, exist_ok=True)
    os.symlink(external / 'cache-target', c3 / '.cache' / 'claude')

    external_prefix = str(external)
    real_lstat = os.lstat

    def guard_lstat(path, *args, **kwargs):
        if os.fspath(path).startswith(external_prefix):
            raise AssertionError(f'preview accessed external path: {path}')
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, 'lstat', guard_lstat)
    report = preview_cleanup(project)

    assert report['blocked'] is False
    assert report['coverage'] == 'complete'
    assert report['candidate_count'] == 0
    assert report['logical_bytes'] == 0
    assert report['estimated_reclaimable_bytes'] == 0
    assert report['by_category'] == {}
    assert report['skipped_by_reason'] == {
        'current_version_symlink_unresolved': 1,
        'path_out_of_bounds': 1,
        'symlink_not_removed': 1,
        'versions_dir_is_symlink': 1,
    }
    assert set(report['skipped_by_reason']) <= SKIP_REASON_CODES


def test_preview_hard_link_reclaim_rules_partial_full_and_cross_category(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root, project = _make_trusted_project(tmp_path)
    ccb = project.ccb_dir
    monkeypatch.setattr(cleanup_preview, 'cleanup_blockers', lambda _project: {})

    # 1. Partial link coverage (one link inside candidate, one outside deletion set) -> 0 reclaimable.
    gemini_home = ccb / 'agents' / 'a1' / 'provider-state' / 'gemini' / 'home'
    partial_file = _write_sized(gemini_home / '.npm' / '_cacache' / 'shared-outside.bin', 16384)
    os.link(partial_file, project_root / 'outside-keep.bin')

    report_partial = preview_cleanup(project)
    assert report_partial['blocked'] is False
    assert report_partial['coverage'] == 'complete'
    assert report_partial['logical_bytes'] == partial_file.lstat().st_size
    assert report_partial['estimated_reclaimable_bytes'] == 0
    assert report_partial['by_category']['gemini_tool_cache']['estimated_reclaimable_bytes'] == 0

    # 2. Full link coverage within ONE category -> counted once in both category and total.
    (project_root / 'outside-keep.bin').unlink()
    partial_file.unlink()
    claude_home = ccb / 'agents' / 'a1' / 'provider-state' / 'claude' / 'home'
    same_a = _write_sized(claude_home / '.cache' / 'claude' / 'dup-a.bin', 12288)
    same_b = claude_home / '.claude' / 'cache' / 'dup-b.bin'
    same_b.parent.mkdir(parents=True, exist_ok=True)
    os.link(same_a, same_b)

    report_same = preview_cleanup(project)
    assert report_same['logical_bytes'] == 2 * same_a.lstat().st_size
    assert report_same['estimated_reclaimable_bytes'] == _blocks(same_a)
    assert report_same['by_category']['claude_tool_cache']['estimated_reclaimable_bytes'] == _blocks(same_a)

    # 3. Full link coverage ACROSS two categories -> counted once at top level, 0 per category.
    cross_a = _write_sized(claude_home / '.claude' / 'telemetry' / 'cross.bin', 8192)
    cross_b = gemini_home / '.cache' / 'node-gyp' / 'cross.bin'
    cross_b.parent.mkdir(parents=True, exist_ok=True)
    os.link(cross_a, cross_b)

    report_cross = preview_cleanup(project)
    assert report_cross['estimated_reclaimable_bytes'] == _blocks(same_a) + _blocks(cross_a)
    assert report_cross['by_category']['claude_tool_cache']['estimated_reclaimable_bytes'] == _blocks(same_a)
    assert report_cross['by_category']['gemini_tool_cache']['estimated_reclaimable_bytes'] == 0


def test_preview_blocks_on_guards_untrusted_project_and_symlinked_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root, project = _make_trusted_project(tmp_path)
    ccb = project.ccb_dir
    _write_sized(ccb / 'agents' / 'a1' / 'provider-state' / 'claude' / 'home' / '.cache' / 'claude' / 'blob', 4096)

    # 1. Running daemon / pending jobs / corrupt ledger blocker.
    monkeypatch.setattr(
        cleanup_preview,
        'cleanup_blockers',
        lambda _p: {'daemon_running': 1, 'pending_jobs_exist': 2, 'pending_delivery': 1},
    )
    blocked = preview_cleanup(project)
    assert blocked['blocked'] is True
    assert blocked['coverage'] == 'partial'
    assert blocked['candidate_count'] is None
    assert blocked['logical_bytes'] is None
    assert blocked['estimated_reclaimable_bytes'] is None
    assert blocked['by_category'] == {}
    assert blocked['skipped_by_reason'] == {}
    assert blocked['errors_by_reason'] == {'daemon_running': 1, 'pending_delivery': 1, 'pending_jobs_exist': 2}

    monkeypatch.setattr(cleanup_preview, 'cleanup_blockers', lambda _p: {'private_filename': 1})
    assert preview_cleanup(project)['errors_by_reason'] == {'guard_error': 1}

    # 2. Platform unsupported blocker.
    monkeypatch.setattr(cleanup_preview, 'cleanup_blockers', lambda _p: {'platform_unsupported': 1})
    unsupported = preview_cleanup(project)
    assert unsupported['blocked'] is True
    assert unsupported['coverage'] == 'unsupported'
    assert unsupported['estimated_reclaimable_bytes'] is None
    assert unsupported['by_category'] == {}

    # 3. Untrusted project fails closed even if guards return empty.
    monkeypatch.setattr(cleanup_preview, 'cleanup_blockers', lambda _p: {})
    untrusted = ResourceProject(
        project_root=project.project_root,
        ccb_dir=project.ccb_dir,
        roots=project.roots,
        errors_by_reason={'identity_corrupt': 1},
        trusted=False,
        source='explicit',
        identity_status='corrupt',
    )
    untrusted_report = preview_cleanup(untrusted)
    assert untrusted_report['blocked'] is True
    assert untrusted_report['coverage'] == 'partial'
    assert untrusted_report['candidate_count'] is None
    assert untrusted_report['estimated_reclaimable_bytes'] is None
    assert 'project_untrusted' in untrusted_report['errors_by_reason']

    # 4. Symlinked top-level .ccb/agents directory fails closed.
    outside_agents = tmp_path / 'outside-agents'
    outside_agents.mkdir()
    shutil.rmtree(ccb / 'agents')
    os.symlink(outside_agents, ccb / 'agents')
    symlink_root_report = preview_cleanup(project)
    assert symlink_root_report['blocked'] is True
    assert symlink_root_report['coverage'] == 'partial'
    assert symlink_root_report['errors_by_reason'] == {'root_via_symlink': 1}
    assert symlink_root_report['candidate_count'] is None
    assert symlink_root_report['by_category'] == {}


def test_preview_fails_closed_on_device_crossings_for_dirs_regular_files_and_markers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, project = _make_trusted_project(tmp_path)
    ccb = project.ccb_dir
    monkeypatch.setattr(cleanup_preview, 'cleanup_blockers', lambda _project: {})
    cache_dir = ccb / 'agents' / 'a1' / 'provider-state' / 'claude' / 'home' / '.cache' / 'claude'
    _write_sized(cache_dir / 'ok.bin', 4096)
    root_dev = ccb.lstat().st_dev
    real_scandir = os.scandir

    # 1. Cross-device REGULAR FILE inside candidate directory must fail closed.
    fake_reg = _FakeEntry(
        cache_dir / 'bind-file.bin',
        mode=stat.S_IFREG | 0o644,
        dev=root_dev + 77,
        ino=990001,
    )
    with monkeypatch.context() as patch:
        def scandir_with_reg(target):
            entries = real_scandir(target)
            target_st = os.fstat(target) if isinstance(target, int) else os.lstat(target)
            if os.path.samestat(target_st, cache_dir.lstat()):
                return _InjectEntries(entries, [fake_reg])
            return entries

        patch.setattr(os, 'scandir', scandir_with_reg)
        reg_report = preview_cleanup(project)

    assert reg_report['blocked'] is True
    assert reg_report['coverage'] == 'partial'
    assert reg_report['errors_by_reason'] == {'mount_point_skipped': 1}
    assert reg_report['candidate_count'] is None
    assert reg_report['logical_bytes'] is None
    assert reg_report['estimated_reclaimable_bytes'] is None
    assert reg_report['by_category'] == {}

    # 2. Cross-device SUBDIRECTORY inside candidate directory must fail closed.
    fake_dir = _FakeEntry(
        cache_dir / 'mnt-sub',
        mode=stat.S_IFDIR | 0o755,
        dev=root_dev + 88,
        ino=990002,
    )
    with monkeypatch.context() as patch:
        def scandir_with_dir(target):
            entries = real_scandir(target)
            target_st = os.fstat(target) if isinstance(target, int) else os.lstat(target)
            if os.path.samestat(target_st, cache_dir.lstat()):
                return _InjectEntries(entries, [fake_dir])
            return entries

        patch.setattr(os, 'scandir', scandir_with_dir)
        dir_report = preview_cleanup(project)

    assert dir_report['blocked'] is True
    assert dir_report['coverage'] == 'partial'
    assert dir_report['errors_by_reason'] == {'mount_point_skipped': 1}
    assert dir_report['candidate_count'] is None
    assert dir_report['estimated_reclaimable_bytes'] is None
    assert dir_report['by_category'] == {}

    # 3. Cross-device projection marker file must fail closed without opening.
    shared_versions = ccb / 'shared-cache' / 'claude' / 'versions'
    _write_sized(shared_versions / '2.1.139', 4096)
    claude_home = ccb / 'agents' / 'a1' / 'provider-state' / 'claude' / 'home'
    versions_link = claude_home / '.local' / 'share' / 'claude' / 'versions'
    versions_link.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(shared_versions, versions_link)
    marker = Path(f'{versions_link}.ccb-projection.json')
    _write_text(marker, '{}')
    real_lstat = os.lstat

    with monkeypatch.context() as patch:
        def lstat_marker_other_dev(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if Path(os.fspath(path)) == marker:
                return SimpleNamespace(
                    st_mode=st.st_mode,
                    st_dev=root_dev + 99,
                    st_ino=st.st_ino,
                    st_nlink=st.st_nlink,
                    st_size=st.st_size,
                    st_blocks=st.st_blocks,
                )
            return st

        patch.setattr(os, 'lstat', lstat_marker_other_dev)
        marker_report = preview_cleanup(project)

    assert marker_report['blocked'] is True
    assert marker_report['coverage'] == 'partial'
    assert marker_report['errors_by_reason'] == {'mount_point_skipped': 1}
    assert marker_report['candidate_count'] is None
    assert marker_report['by_category'] == {}


def test_preview_fails_closed_on_permission_vanished_and_budget_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, project = _make_trusted_project(tmp_path)
    ccb = project.ccb_dir
    monkeypatch.setattr(cleanup_preview, 'cleanup_blockers', lambda _project: {})

    claude_home = ccb / 'agents' / 'a1' / 'provider-state' / 'claude' / 'home'
    cache_dir = claude_home / '.cache' / 'claude'
    nested_dir = cache_dir / 'sub1' / 'sub2'
    victim = _write_sized(nested_dir / 'blob.bin', 4096)
    _write_sized(claude_home / '.claude' / 'cache' / 'other.bin', 4096)
    real_scandir = os.scandir

    # 1. Permission error mid-scan -> blocked=True, no candidates promised.
    with monkeypatch.context() as patch:
        def denied_scandir(target):
            target_st = os.fstat(target) if isinstance(target, int) else os.lstat(target)
            if os.path.samestat(target_st, nested_dir.lstat()):
                raise PermissionError(errno.EACCES, 'denied')
            return real_scandir(target)

        patch.setattr(os, 'scandir', denied_scandir)
        perm_report = preview_cleanup(project)

    assert perm_report['blocked'] is True
    assert perm_report['coverage'] == 'partial'
    assert perm_report['errors_by_reason'] == {'permission_denied': 1}
    assert perm_report['candidate_count'] is None
    assert perm_report['estimated_reclaimable_bytes'] is None
    assert perm_report['by_category'] == {}

    # 2. Max depth exceeded -> blocked=True, no candidates promised.
    with monkeypatch.context() as patch:
        patch.setattr(cleanup_preview, 'MAX_DEPTH', 1)
        depth_report = preview_cleanup(project)

    assert depth_report['blocked'] is True
    assert depth_report['errors_by_reason'] == {'max_depth_exceeded': 1}
    assert depth_report['candidate_count'] is None
    assert depth_report['by_category'] == {}

    # 3. Directory budget exceeded -> blocked=True, no candidates promised.
    with monkeypatch.context() as patch:
        patch.setattr(cleanup_preview, 'MAX_TRACKED_DIRECTORIES', 1)
        dir_budget_report = preview_cleanup(project)

    assert dir_budget_report['blocked'] is True
    assert dir_budget_report['errors_by_reason'] == {'directory_budget_exceeded': 1}
    assert dir_budget_report['candidate_count'] is None
    assert dir_budget_report['by_category'] == {}

    # 4. Candidate budget exceeded -> blocked=True, no candidates promised.
    with monkeypatch.context() as patch:
        patch.setattr(cleanup_preview, 'MAX_CANDIDATES', 1)
        cand_budget_report = preview_cleanup(project)

    assert cand_budget_report['blocked'] is True
    assert cand_budget_report['errors_by_reason'] == {'candidate_budget_exceeded': 1}
    assert cand_budget_report['candidate_count'] is None
    assert cand_budget_report['by_category'] == {}

    # 5. Multi-link identity budget exceeded -> blocked=True, no candidates promised.
    link_copy = nested_dir / 'blob-link.bin'
    os.link(victim, link_copy)
    with monkeypatch.context() as patch:
        patch.setattr(cleanup_preview, 'MAX_TRACKED_LINKS', 0)
        id_budget_report = preview_cleanup(project)

    assert id_budget_report['blocked'] is True
    assert id_budget_report['errors_by_reason'] == {'identity_budget_exceeded': 1}
    assert id_budget_report['candidate_count'] is None
    assert id_budget_report['by_category'] == {}
    link_copy.unlink()

    # 6. Entry vanishes mid-scan -> blocked=True, no candidates promised.
    with monkeypatch.context() as patch:
        def vanishing_scandir(target):
            entries = real_scandir(target)
            target_st = os.fstat(target) if isinstance(target, int) else os.lstat(target)
            if os.path.samestat(target_st, nested_dir.lstat()):
                return _VanishEntry(entries, victim)
            return entries

        patch.setattr(os, 'scandir', vanishing_scandir)
        vanish_report = preview_cleanup(project)

    assert vanish_report['blocked'] is True
    assert vanish_report['coverage'] == 'partial'
    assert vanish_report['errors_by_reason'] == {'vanished': 1}
    assert vanish_report['candidate_count'] is None
    assert vanish_report['by_category'] == {}


def test_preview_reports_unsupported_when_allocated_blocks_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, project = _make_trusted_project(tmp_path)
    ccb = project.ccb_dir
    monkeypatch.setattr(cleanup_preview, 'cleanup_blockers', lambda _project: {})
    blob = _write_sized(ccb / 'agents' / 'a1' / 'provider-state' / 'gemini' / 'home' / '.npm' / '_cacache' / 'b', 4096)
    monkeypatch.setattr(cleanup_preview, '_blocks_supported', lambda: False)

    report = preview_cleanup(project)

    assert report['blocked'] is False
    assert report['coverage'] == 'unsupported'
    assert report['errors_by_reason'] == {'allocated_blocks_unsupported': 1}
    assert report['candidate_count'] == 1
    assert report['logical_bytes'] == blob.lstat().st_size
    assert report['estimated_reclaimable_bytes'] is None
    assert report['by_category']['gemini_tool_cache']['estimated_reclaimable_bytes'] is None
    assert set(report['errors_by_reason']) <= PREVIEW_ERROR_CODES


def test_preview_supports_trusted_relocated_runtime_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root = (tmp_path / 'relocated-repo').resolve()
    ccb = project_root / '.ccb'
    ccb.mkdir(parents=True)
    _write_identity(project_root, project_id=_PROJECT_ID_A)

    runtime_base = (tmp_path / 'runtime-home').resolve()
    runtime_root = runtime_base / _PROJECT_ID_A
    runtime_root.mkdir(parents=True)
    monkeypatch.setenv('CCB_RUNTIME_STATE_HOME', str(runtime_base))
    _write_text(
        ccb / path_helpers.RUNTIME_ROOT_REF_FILENAME,
        json.dumps(
            {
                'schema_version': 1,
                'record_type': path_helpers.RUNTIME_ROOT_REF_RECORD_TYPE,
                'project_id': _PROJECT_ID_A,
                'runtime_state_root': str(runtime_root),
                'created_at': '2026-12-01T00:00:00Z',
            }
        ),
    )
    _write_text(
        runtime_root / path_helpers.RUNTIME_ROOT_MARKER_FILENAME,
        json.dumps(
            {
                'schema_version': 1,
                'record_type': path_helpers.RUNTIME_ROOT_RECORD_TYPE,
                'project_id': _PROJECT_ID_A,
                'project_root': str(project_root),
                'anchor_path': str(ccb),
                'runtime_root_path': str(runtime_root),
                'created_at': '2026-12-01T00:00:00Z',
            }
        ),
    )
    cache_blob = _write_sized(runtime_root / 'agents' / 'a1' / 'provider-state' / 'claude' / 'home' / '.cache' / 'claude' / 'x', 2048)

    project = resolve_project(project_root)
    assert project.trusted is True
    assert project.runtime_root == runtime_root
    monkeypatch.setattr(cleanup_preview, 'cleanup_blockers', lambda _project: {})

    report = preview_cleanup(project)
    assert report['blocked'] is False
    assert report['coverage'] == 'complete'
    assert report['candidate_count'] == 1
    assert report['logical_bytes'] == cache_blob.lstat().st_size
    assert report['estimated_reclaimable_bytes'] == _blocks(cache_blob)


def test_incomplete_selection_cannot_execute_partial_candidates(tmp_path: Path, monkeypatch) -> None:
    root, project = _make_trusted_project(tmp_path)
    home = project.ccb_dir / 'agents' / 'a1' / 'provider-state' / 'gemini' / 'home'
    first = _write_sized(home / '.npm' / '_cacache' / 'blob', 4096)
    second = _write_sized(home / '.cache' / 'node-gyp' / 'blob', 4096)
    monkeypatch.setattr(cleanup_service, 'inspect_daemon', lambda _ctx: (None, None, _stopped_inspection()))
    monkeypatch.setattr(cleanup_preview, 'MAX_CANDIDATES', 1)
    with pytest.raises(RuntimeError, match='incomplete project cache inventory'):
        cleanup_project_storage(_cleanup_context(root), SimpleNamespace())
    assert first.is_file() and second.is_file()


def test_ambiguous_active_version_link_cannot_authorize_pruning(tmp_path: Path, monkeypatch) -> None:
    _, project = _make_trusted_project(tmp_path)
    monkeypatch.setattr(cleanup_preview, 'cleanup_blockers', lambda _p: {})
    home = project.ccb_dir / 'agents' / 'a1' / 'provider-state' / 'claude' / 'home'
    versions = home / '.local' / 'share' / 'claude' / 'versions'
    for version in ('1', '2', '3'):
        _write_sized(versions / version / 'claude', 4096)
    (versions / 'alias').symlink_to(versions / '1' / 'nested')
    binary = home / '.local' / 'bin' / 'claude'
    binary.parent.mkdir(parents=True)
    binary.symlink_to(versions / 'alias' / '..' / '3' / 'claude')
    report = preview_cleanup(project)
    assert report['candidate_count'] == 0
    assert report['skipped_by_reason'] == {'current_version_symlink_unresolved': 1}


def test_cleanup_project_storage_refuses_dry_run_before_locking_or_mutating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_root, _ = _make_trusted_project(tmp_path)
    cache_blob = _write_sized(
        project_root / '.ccb' / 'agents' / 'a1' / 'provider-state' / 'claude' / 'home' / '.cache' / 'claude' / 'blob',
        2048,
    )
    monkeypatch.setattr(
        cleanup_service,
        'file_lock',
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError('file_lock must not be acquired on dry_run')),
    )

    with pytest.raises(RuntimeError, match='dry-run'):
        cleanup_project_storage(_cleanup_context(project_root), SimpleNamespace(dry_run=True))

    assert cache_blob.is_file()
    assert not (project_root / '.ccb' / 'ccbd' / 'startup.lock').exists()
