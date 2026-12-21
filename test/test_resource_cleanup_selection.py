from __future__ import annotations

import os
from pathlib import Path
import sys
import time

import pytest

from project.identity_store import ensure_project_identity
from resource_usage import cleanup_selection as selection
from resource_usage.cleanup_selection import SelectionError, execute_selection, review_selection
from resource_usage.discovery import resolve_project


pytestmark = pytest.mark.skipif(sys.platform not in ('linux', 'darwin'), reason='descriptor-based cleanup')
CLAUDE = 'claude_tool_cache'
GEMINI = 'gemini_tool_cache'


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    for name in ('HOME', 'XDG_STATE_HOME', 'XDG_RUNTIME_DIR', 'XDG_CACHE_HOME', 'TMPDIR'):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.delenv('CCB_RUNTIME_STATE_HOME', raising=False)


def _file(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'abc' * 2048)
    return path


def _fixture(root: Path):
    ccb = root / '.ccb'
    ccb.mkdir(parents=True)
    ensure_project_identity(root)
    providers = ccb / 'agents' / 'alpha' / 'provider-state'
    a = _file(providers / 'claude' / 'home' / '.cache' / 'claude' / 'sub' / 'a')
    b = _file(providers / 'gemini' / 'home' / '.cache' / 'node-gyp' / 'b')
    return resolve_project(root), a, b


def test_review_no_writes_and_only_selected_cache_tree_removed(tmp_path):
    project, a, b = _fixture(tmp_path)
    keep = [b] + [_file(project.ccb_dir / name) for name in (
        'shared-cache/gemini/blob', 'agents/alpha/provider-state/omp/home/.cache/blob',
        'agents/alpha/provider-state/claude/home/.claude/projects/transcript',
        'workspaces/alpha/keep', 'ccb_memory.md', 'recovery-backup/keep',
    )]
    before = {path: path.stat().st_mtime_ns for path in tmp_path.rglob('*')}
    result = review_selection(project, [CLAUDE])
    assert before == {path: path.stat().st_mtime_ns for path in tmp_path.rglob('*')}
    assert result['candidate_count'] == 1
    assert result['logical_bytes'] == a.stat().st_size
    assert result['estimated_reclaimable_bytes'] == a.stat().st_blocks * 512
    assert str(tmp_path) not in str(result)
    digest = result['digest']
    assert execute_selection(project, [CLAUDE], digest) == {'removed_count': 1, 'categories': [CLAUDE]}
    assert not a.parents[1].exists()
    assert all(path.read_bytes() == b'abc' * 2048 for path in keep)
    with pytest.raises(SelectionError, match='stale'):
        execute_selection(project, [CLAUDE], digest)


def test_hardlink_estimates_follow_selection_not_full_preview(tmp_path):
    project, a, b = _fixture(tmp_path)
    b.unlink()
    os.link(a, b)
    assert review_selection(project, [CLAUDE])['estimated_reclaimable_bytes'] == 0
    both = review_selection(project, [GEMINI, CLAUDE])
    assert both['estimated_reclaimable_bytes'] == a.stat().st_blocks * 512
    assert both['logical_bytes'] == 2 * a.stat().st_size
    assert execute_selection(project, [CLAUDE, GEMINI], both['digest'])['removed_count'] == 2
    assert not a.exists() and not b.exists()


@pytest.mark.parametrize('bad', [[], [CLAUDE, CLAUDE], ['legacy_project_cache'], ['legacy_claude_cache_link'],
                                 ['../agents'], ['omp'], [None], [False], [[GEMINI]], 'claude_tool_cache'])
def test_selection_never_falls_back_to_all(tmp_path, bad):
    project, a, b = _fixture(tmp_path)
    with pytest.raises(SelectionError, match='invalid_selection'):
        review_selection(project, bad)
    with pytest.raises(SelectionError, match='invalid_selection'):
        execute_selection(project, bad, '0' * 64)
    assert a.exists() and b.exists() and not (project.ccb_dir / 'ccbd').exists()


def test_digest_binding_and_preflight_all_before_first_removal(tmp_path):
    project, a, b = _fixture(tmp_path / 'one')
    other, x, y = _fixture(tmp_path / 'two')
    selected = [CLAUDE, GEMINI]
    digest = review_selection(project, selected)['digest']
    for scope, choices in [(other, selected), (project, [GEMINI])]:
        with pytest.raises(SelectionError, match='stale'):
            execute_selection(scope, choices, digest)
    b.write_bytes(b'def' * 2048)
    os.utime(b, (1, 1))
    with pytest.raises(SelectionError, match='stale'):
        execute_selection(project, selected, digest)
    assert all(path.exists() for path in (a, b, x, y))


@pytest.mark.parametrize('case', ['nested', 'ancestor', 'lock', 'budget', 'live', 'busy', 'fifo'])
def test_recheck_unsafe_or_changed_scope(tmp_path, case, monkeypatch):
    project, a, b = _fixture(tmp_path / 'repo')
    digest = review_selection(project, [CLAUDE])['digest']
    outside = _file(tmp_path / 'outside' / 'a')
    lock = project.ccb_dir / 'ccbd' / 'startup.lock'
    lock.parent.mkdir(exist_ok=True)
    expected = 'blocked'
    if case == 'nested':
        (a.parent / 'link').symlink_to(outside)
    elif case == 'ancestor':
        a.parent.rename(a.parent.with_name('moved'))
        a.parent.symlink_to(outside.parent, target_is_directory=True)
    elif case == 'fifo':
        os.mkfifo(a.parent / 'pipe')
    elif case == 'budget':
        monkeypatch.setattr(selection, '_MAX_ENTRIES', 1)
    elif case == 'lock':
        lock.symlink_to(outside)
    elif case == 'live':
        (lock.parent / 'lifecycle.json').write_text('invalid')
    else:
        import fcntl
        expected = 'busy'
    with (lock.parent / ('startup.lock' if case == 'busy' else 'other')).open('a') as handle:
        if case == 'busy':
            fcntl.flock(handle, fcntl.LOCK_EX)
        with pytest.raises(SelectionError, match=expected):
            execute_selection(project, [CLAUDE], digest)
    assert outside.read_bytes() == b'abc' * 2048 and a.exists() and b.exists()


def test_new_blocker_under_lock_stops_deletion(tmp_path, monkeypatch):
    project, a, _ = _fixture(tmp_path)
    digest = review_selection(project, [CLAUDE])['digest']
    lock = project.ccb_dir / 'ccbd' / 'startup.lock'
    monkeypatch.setattr(selection.preview, 'cleanup_blockers', lambda _: {'agent_active': 1} if lock.exists() else {})
    with pytest.raises(SelectionError, match='blocked'):
        execute_selection(project, [CLAUDE], digest)
    assert a.exists()


def test_prune_old_version_and_expired_logs_only(tmp_path):
    project, a, b = _fixture(tmp_path)
    home = a.parents[3]
    versions = home / '.local/share/claude/versions'
    old, rollback, current = [_file(versions / version / 'claude') for version in ('2.1.132', '2.1.133', '2.1.137')]
    (home / '.local/bin').mkdir()
    (home / '.local/bin/claude').symlink_to('../share/claude/versions/2.1.137/claude')
    runtime = project.ccb_dir / 'agents/alpha/provider-runtime/omp'
    expired = _file(runtime / 'pane-crash-123.log')
    recent = _file(runtime / 'pane-crash-456.log')
    t = time.time() - 10 * 86400
    os.utime(expired, (t, t))
    selected = ['pane_crash_log', 'claude_version_cache']
    result = review_selection(project, selected)
    assert execute_selection(project, selected, result['digest'])['removed_count'] == 2
    assert not old.exists() and not expired.exists()
    assert all(path.exists() for path in (current, rollback, recent, a, b))


def test_added_file_during_removal_survives_partial_result(tmp_path, monkeypatch):
    project, a, b = _fixture(tmp_path)
    digest = review_selection(project, [CLAUDE, GEMINI])['digest']
    late = a.parent / 'new'
    original = selection._remove

    def add_after_unlink(parent, entry, progress):
        original(parent, entry, progress)
        if entry.name == 'a':
            late.write_bytes(b'not reviewed')

    monkeypatch.setattr(selection, '_remove', add_after_unlink)
    with pytest.raises(SelectionError, match='partial'):
        execute_selection(project, [CLAUDE, GEMINI], digest)
    assert not a.exists() and late.read_bytes() == b'not reviewed' and b.exists()


def test_lock_release_error_after_deletion_reports_partial(tmp_path, monkeypatch):
    from contextlib import contextmanager

    project, a, b = _fixture(tmp_path)
    digest = review_selection(project, [CLAUDE])['digest']
    original = selection._startup_lock

    @contextmanager
    def release_failure(root):
        with original(root) as check_lock:
            yield check_lock
        raise OSError('lock close failed')

    monkeypatch.setattr(selection, '_startup_lock', release_failure)
    with pytest.raises(SelectionError, match='partial'):
        execute_selection(project, [CLAUDE], digest)
    assert not a.exists() and b.exists()


def test_replaced_project_directory_even_with_original_anchor(tmp_path):
    root = tmp_path / 'repo'
    project, a, _ = _fixture(root)
    digest = review_selection(project, [CLAUDE])['digest']
    moved = root.rename(tmp_path / 'old')
    root.mkdir()
    (moved / '.ccb').rename(root / '.ccb')
    with pytest.raises(SelectionError, match='stale'):
        execute_selection(project, [CLAUDE], digest)
    assert a.is_file()


def test_relocated_runtime_lock_and_marker_binding(tmp_path, monkeypatch):
    from storage.paths import PathLayout

    root = tmp_path / 'repo'
    project, a, _ = _fixture(root)
    monkeypatch.setenv('CCB_RUNTIME_STATE_HOME', str(tmp_path / 'runtime'))
    layout = PathLayout(root)
    layout.ensure_runtime_state_root()
    relocated = resolve_project(root)
    assert relocated.runtime_root == layout.runtime_state_root
    cache = _file(relocated.runtime_root / a.relative_to(project.ccb_dir))
    digest = review_selection(relocated, [CLAUDE])['digest']
    marker = layout.runtime_root_marker_path
    saved = marker.read_bytes()
    marker.write_bytes(b'{}')
    with pytest.raises(SelectionError, match='blocked'):
        execute_selection(relocated, [CLAUDE], digest)
    assert cache.exists() and not (layout.ccbd_dir / 'startup.lock').exists()
    marker.write_bytes(saved)
    execute_selection(relocated, [CLAUDE], digest)
    assert not cache.exists() and a.exists() and (layout.ccbd_dir / 'startup.lock').is_file()


def test_missing_relocation_does_not_use_local_lock(tmp_path, monkeypatch):
    project, a, _ = _fixture(tmp_path / 'repo')
    digest = review_selection(project, [CLAUDE])['digest']
    monkeypatch.setenv('CCB_RUNTIME_STATE_HOME', str(tmp_path / 'not-created'))
    with pytest.raises(SelectionError, match='blocked'):
        execute_selection(project, [CLAUDE], digest)
    assert a.exists() and not (project.ccb_dir / 'ccbd').exists()


@pytest.mark.parametrize('bad_digest', ['', 'A' * 64, '0' * 63, '0' * 64 + '\n', None])
def test_malformed_confirmation_cannot_create_startup_lock(tmp_path, bad_digest):
    project, a, _ = _fixture(tmp_path)
    with pytest.raises(SelectionError, match='invalid_selection'):
        execute_selection(project, [CLAUDE], bad_digest)
    assert a.exists() and not (project.ccb_dir / 'ccbd').exists()


def test_no_estimate_or_missing_guard_evidence_refuses_review(tmp_path, monkeypatch):
    project, a, _ = _fixture(tmp_path)
    with monkeypatch.context() as changed:
        changed.setattr(selection.preview, '_allocated', lambda _: None)
        with pytest.raises(SelectionError, match='unsupported'):
            review_selection(project, [CLAUDE])
    monkeypatch.setattr(selection.preview, 'cleanup_blockers', lambda _: None)
    with pytest.raises(SelectionError, match='blocked'):
        review_selection(project, [CLAUDE])
    assert a.exists() and not (project.ccb_dir / 'ccbd').exists()
