from __future__ import annotations

from io import StringIO
import json

import pytest

from cli import phase2
from cli.models import ParsedCleanupCommand
from cli.phase2_runtime.handlers_ops import handle_cleanup
from project.identity_store import ensure_project_identity
from resource_usage import cleanup_selection


_DIGEST = '0123456789abcdef' * 4


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    for name in ('HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'XDG_CACHE_HOME', 'XDG_CONFIG_HOME'):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.delenv('CCB_RUNTIME_STATE_HOME', raising=False)

    def forbid(*args, **kwargs):
        pytest.fail('selective cleanup attempted project bootstrap or legacy execution')

    for name in ('_build_context', 'ensure_bootstrap_project_config', '_dispatch', 'cleanup_project_storage'):
        monkeypatch.setattr(phase2, name, forbid)


def _run(root, *args, code=0):
    out, err = StringIO(), StringIO()
    assert phase2.maybe_handle_phase2(args, cwd=root, stdout=out, stderr=err) == code, err.getvalue()
    text = out.getvalue() + err.getvalue()
    assert str(root) not in text and 'private-' not in text
    if code:
        assert not out.getvalue()
    else:
        assert not err.getvalue()
    return text


def test_selective_cleanup_review_text_and_json_early_dispatch(tmp_path, monkeypatch):
    root = tmp_path / 'private-proj'
    (root / '.ccb').mkdir(parents=True)
    ensure_project_identity(root)

    seen = {}

    def fake_review(project, categories):
        seen['project_root'] = project.project_root
        seen['categories'] = categories
        return {
            'categories': sorted(set(categories)),
            'candidate_count': 3,
            'logical_bytes': 4096,
            'estimated_reclaimable_bytes': 4096,
            'digest': _DIGEST,
        }

    monkeypatch.setattr(cleanup_selection, 'review_selection', fake_review)

    text = _run(
        tmp_path,
        '--project', root.name,
        'cleanup', '--select', 'pane_crash_log', '--select', 'claude_tool_cache', '--dry-run',
    )
    assert seen == {
        'project_root': root.resolve(),
        'categories': ['pane_crash_log', 'claude_tool_cache'],
    }
    assert 'scope: current_project' in text
    assert 'categories: claude_tool_cache,pane_crash_log' in text
    assert 'candidate_count=3' in text
    assert f'digest: {_DIGEST}' in text
    assert 'irreversible' in text
    assert 'auto-retry' in text

    payload = json.loads(
        _run(
            tmp_path,
            '--project', root.name,
            'cleanup', '--select', 'pane_crash_log', '--dry-run', '--json',
        )
    )
    assert payload == {
        'categories': ['pane_crash_log'],
        'candidate_count': 3,
        'logical_bytes': 4096,
        'estimated_reclaimable_bytes': 4096,
        'digest': _DIGEST,
    }


def test_selective_cleanup_execute_text_and_json_early_dispatch(tmp_path, monkeypatch):
    root = tmp_path / 'private-proj'
    (root / '.ccb').mkdir(parents=True)
    ensure_project_identity(root)

    seen = {}

    def fake_execute(project, categories, digest):
        seen['project_root'] = project.project_root
        seen['categories'] = categories
        seen['digest'] = digest
        return {
            'categories': sorted(set(categories)),
            'removed_count': 2,
        }

    monkeypatch.setattr(cleanup_selection, 'execute_selection', fake_execute)

    text = _run(
        tmp_path,
        '--project', root.name,
        'cleanup', '--select', 'pane_crash_log', '--confirm', _DIGEST,
    )
    assert seen == {
        'project_root': root.resolve(),
        'categories': ['pane_crash_log'],
        'digest': _DIGEST,
    }
    assert 'scope: current_project' in text
    assert 'categories: pane_crash_log' in text
    assert 'removed_count: 2' in text
    assert 'irreversible' in text
    assert 'no automatic retry' in text

    payload = json.loads(
        _run(
            tmp_path,
            '--project', root.name,
            'cleanup', '--select', 'pane_crash_log', '--confirm', _DIGEST, '--json',
        )
    )
    assert payload == {'categories': ['pane_crash_log'], 'removed_count': 2}


def test_selective_cleanup_errors_are_sanitized_and_never_retry(tmp_path, monkeypatch):
    root = tmp_path / 'private-proj'
    (root / '.ccb').mkdir(parents=True)
    ensure_project_identity(root)

    for code_name in ('invalid_selection', 'blocked', 'stale', 'busy', 'unsupported', 'partial'):
        monkeypatch.setattr(
            cleanup_selection,
            'execute_selection',
            lambda _p, _c, _d, err=code_name: (_ for _ in ()).throw(cleanup_selection.SelectionError(err)),
        )
        err_text = _run(
            tmp_path,
            '--project', root.name,
            'cleanup', '--select', 'pane_crash_log', '--confirm', _DIGEST,
            code=1,
        )
        assert f'error: {code_name}' in err_text
        if code_name == 'partial':
            assert 'partially complete' in err_text
            assert 'do not auto-retry' in err_text
        else:
            assert 'no automatic retry' in err_text

    monkeypatch.setattr(
        cleanup_selection,
        'review_selection',
        lambda _p, _c: (_ for _ in ()).throw(cleanup_selection.SelectionError('/tmp/private-secret/path')),
    )
    err_text = _run(
        tmp_path,
        '--project', root.name,
        'cleanup', '--select', 'pane_crash_log', '--dry-run',
        code=1,
    )
    assert 'error: error' in err_text
    assert 'private-secret' not in err_text

    missing_err = _run(
        tmp_path,
        '--project', 'private-missing',
        'cleanup', '--select', 'pane_crash_log', '--dry-run',
        code=1,
    )
    assert 'invalid or unavailable project' in missing_err


def test_handle_cleanup_refuses_selective_commands():
    cmd = ParsedCleanupCommand(
        project=None,
        selected_categories=('pane_crash_log',),
        confirm_digest=_DIGEST,
    )
    with pytest.raises(ValueError, match='selective cleanup requires early dispatch'):
        handle_cleanup(None, cmd, StringIO(), None)
