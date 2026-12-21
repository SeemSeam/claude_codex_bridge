from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

from project.identity_store import ensure_project_identity
from resource_usage import cleanup_selection as selection
from resource_usage.cleanup_preview import CleanupCandidate, CleanupPlan
from resource_usage.cleanup_selection import (
    SelectionError, execute_agent_cache, execute_selection, review_agent_caches, review_selection,
)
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


def _fixture(root: Path, agents=('alpha', 'beta')):
    ccb = root / '.ccb'
    ccb.mkdir(parents=True)
    ensure_project_identity(root)
    for agent in agents:
        _file(ccb / 'agents' / agent / 'provider-state' / 'claude' / 'home' / '.cache' / 'claude' / 'sub' / 'a')
    return resolve_project(root)


def _group(groups, agent, category):
    return next(g for g in groups if g['agent'] == agent and g['category'] == category)


def _cache(project, agent, provider='claude'):
    return project.ccb_dir / 'agents' / agent / 'provider-state' / provider / 'home' / '.cache' / (
        'claude/sub/a' if provider == 'claude' else 'node-gyp/b')


def test_groups_split_same_category_per_agent_from_one_inventory(tmp_path, monkeypatch):
    project = _fixture(tmp_path)
    gemini = _file(_cache(project, 'alpha', 'gemini'))
    keep = [_file(project.ccb_dir / name) for name in (
        'shared-cache/gemini/blob', 'agents/alpha/provider-state/claude/home/.claude/projects/transcript',
        'workspaces/alpha/keep', 'ccb_memory.md',
    )]
    plans = []
    original = selection.preview.plan_in_project_cleanup
    monkeypatch.setattr(selection.preview, 'plan_in_project_cleanup',
                        lambda *a, **k: (plans.append(1), original(*a, **k))[1])
    before = {path: path.stat().st_mtime_ns for path in tmp_path.rglob('*')}
    groups = review_agent_caches(project)
    assert len(plans) == 1
    assert before == {path: path.stat().st_mtime_ns for path in tmp_path.rglob('*')}
    assert [(g['agent'], g['category']) for g in groups] == [
        ('alpha', CLAUDE), ('alpha', GEMINI), ('beta', CLAUDE)]
    size = _cache(project, 'alpha').stat().st_size
    for group in groups:
        assert set(group) == {'agent', 'category', 'logical_bytes', 'estimated_reclaimable_bytes',
                              'digest', 'candidate_count'}
        assert group['logical_bytes'] == size and group['candidate_count'] == 1
        assert str(tmp_path) not in str(group)
    assert len({g['digest'] for g in groups}) == 3
    assert execute_agent_cache(project, 'alpha', CLAUDE, _group(groups, 'alpha', CLAUDE)['digest']) == {
        'agent': 'alpha', 'category': CLAUDE, 'removed_count': 1}
    assert not _cache(project, 'alpha').exists()
    assert _cache(project, 'beta').exists() and gemini.exists()
    assert all(path.read_bytes() == b'abc' * 2048 for path in keep)


def test_group_digest_cannot_cross_agent_project_or_legacy_api(tmp_path):
    project = _fixture(tmp_path / 'one')
    other = _fixture(tmp_path / 'two')
    groups = review_agent_caches(project)
    beta = _group(groups, 'beta', CLAUDE)['digest']
    for scope, agent, category, digest in [
        (project, 'alpha', CLAUDE, beta),            # another agent
        (project, 'alpha', GEMINI, beta),            # another category
        (project, 'nope', CLAUDE, beta),             # unknown agent
        (other, 'beta', CLAUDE, beta),               # another project
    ]:
        with pytest.raises(SelectionError, match='stale'):
            execute_agent_cache(scope, agent, category, digest)
    legacy = review_selection(project, [CLAUDE])['digest']
    with pytest.raises(SelectionError, match='stale'):
        execute_agent_cache(project, 'beta', CLAUDE, legacy)
    with pytest.raises(SelectionError, match='stale'):
        execute_selection(project, [CLAUDE], beta)
    assert all(_cache(project, agent).exists() for agent in ('alpha', 'beta'))
    assert all(_cache(other, agent).exists() for agent in ('alpha', 'beta'))
    assert execute_selection(project, [CLAUDE], legacy)['removed_count'] == 2
    assert not _cache(project, 'alpha').exists() and not _cache(project, 'beta').exists()


def test_drift_outside_group_keeps_digest_and_inside_stales_it(tmp_path):
    project = _fixture(tmp_path)
    alpha = _group(review_agent_caches(project), 'alpha', CLAUDE)['digest']
    _cache(project, 'beta').unlink()
    _file(_cache(project, 'beta'))
    assert _group(review_agent_caches(project), 'alpha', CLAUDE)['digest'] == alpha
    late = _cache(project, 'alpha').parent / 'late'
    late.write_bytes(b'abc' * 2048)
    with pytest.raises(SelectionError, match='stale'):
        execute_agent_cache(project, 'alpha', CLAUDE, alpha)
    assert late.exists() and _cache(project, 'alpha').exists()
    late.unlink()
    # Removing the extra file does not restore the directory version. Review again.
    alpha = _group(review_agent_caches(project), 'alpha', CLAUDE)['digest']
    execute_agent_cache(project, 'alpha', CLAUDE, alpha)
    assert not _cache(project, 'alpha').exists() and _cache(project, 'beta').exists()
    with pytest.raises(SelectionError, match='stale'):
        execute_agent_cache(project, 'alpha', CLAUDE, alpha)


@pytest.mark.parametrize('case', ['active', 'nested_link', 'unattributed', 'untrusted'])
def test_protection_blocks_removal(tmp_path, monkeypatch, case):
    root = tmp_path / 'repo'
    project = _fixture(root)
    cache = _cache(project, 'alpha')
    lock = project.ccb_dir / 'ccbd' / 'startup.lock'
    digest = _group(review_agent_caches(project), 'alpha', CLAUDE)['digest']
    expected = 'blocked'
    if case == 'active':
        monkeypatch.setattr(selection.preview, 'cleanup_blockers',
                            lambda _: {'agent_active': 1} if lock.exists() else {})
    elif case == 'nested_link':
        (cache.parent / 'link').symlink_to(_file(tmp_path / 'outside' / 'a'))
    elif case == 'untrusted':
        object.__setattr__(project, 'trusted', False)
    else:
        # A candidate outside agents/<name>/ is owned by nobody: never removed via an agent name.
        shared = _file(project.ccb_dir / 'shared-cache' / 'claude' / 'x')
        original = selection.preview.plan_in_project_cleanup

        def plan(runtime, **kwargs):
            result = original(runtime, **kwargs)
            return CleanupPlan(
                candidates=result.candidates + (CleanupCandidate(
                    category=CLAUDE, provider='claude', kind='tool_cache', reason='rebuildable_claude_cache',
                    path=shared, root=shared.parent, stat_result=os.lstat(shared)),),
                skipped=result.skipped, errors=result.errors)
        monkeypatch.setattr(selection.preview, 'plan_in_project_cleanup', plan)
        # Review refuses rather than listing an unowned group; no agent name reaches the file.
        with pytest.raises(SelectionError, match='blocked'):
            review_agent_caches(project)
        with pytest.raises(SelectionError, match='blocked'):
            execute_agent_cache(project, None, CLAUDE, '0' * 64)
        assert execute_agent_cache(project, 'alpha', CLAUDE, digest) == {
            'agent': 'alpha', 'category': CLAUDE, 'removed_count': 1}
        assert shared.read_bytes() == b'abc' * 2048 and _cache(project, 'beta').exists()
        return
    with pytest.raises(SelectionError, match=expected):
        execute_agent_cache(project, 'alpha', CLAUDE, digest)
    assert cache.exists()


@pytest.mark.parametrize('agent', [
    '../alpha', 'alpha/x', '', '.', '..', 1, True, [], 'a\x00b', 'x' * 33, 'a\nb', 'a\\b', '\udcff',
])
@pytest.mark.parametrize('category', [CLAUDE, 'legacy_project_cache', [], 'omp'])
def test_malformed_request_cannot_create_startup_lock(tmp_path, agent, category):
    project = _fixture(tmp_path)
    with pytest.raises(SelectionError, match='invalid_selection'):
        execute_agent_cache(project, agent, category, '0' * 64)
    assert not (project.ccb_dir / 'ccbd').exists()
    assert _cache(project, 'alpha').exists()


@pytest.mark.parametrize('digest', ['', 'A' * 64, '0' * 63, None])
def test_malformed_digest_cannot_create_startup_lock(tmp_path, digest):
    project = _fixture(tmp_path)
    with pytest.raises(SelectionError, match='invalid_selection'):
        execute_agent_cache(project, 'alpha', CLAUDE, digest)
    assert not (project.ccb_dir / 'ccbd').exists()


def test_agent_digest_binds_like_selection_on_shared_root(tmp_path):
    project = _fixture(tmp_path)
    groups = review_agent_caches(project)
    (project.ccb_dir / 'agents' / 'beta').rename(project.ccb_dir / 'agents' / 'gamma')
    after = {(g['agent'], g['category']): g['digest'] for g in review_agent_caches(project)}
    assert after[('alpha', CLAUDE)] == _group(groups, 'alpha', CLAUDE)['digest']
    assert ('beta', CLAUDE) not in after
    execute_agent_cache(project, 'alpha', CLAUDE, after[('alpha', CLAUDE)])
    assert not _cache(project, 'alpha').exists() and _cache(project, 'gamma').is_file()
