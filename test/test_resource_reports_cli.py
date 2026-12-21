from io import StringIO
import json

import pytest

from cli import phase2
from project.identity_store import ensure_project_identity
from storage.paths import PathLayout


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    for name in ('HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'XDG_CACHE_HOME', 'XDG_CONFIG_HOME'):
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.delenv('CCB_RUNTIME_STATE_HOME', raising=False)

    def forbid(*args, **kwargs):
        pytest.fail('read-only report attempted project initialization or execution')

    for name in ('_build_context', 'ensure_bootstrap_project_config', '_dispatch', 'cleanup_project_storage'):
        monkeypatch.setattr(phase2, name, forbid)


def run(root, *args, code=0):
    out, err = StringIO(), StringIO()
    assert phase2.maybe_handle_phase2(args, cwd=root, stdout=out, stderr=err) == code, err.getvalue()
    text = out.getvalue() + err.getvalue()
    assert str(root) not in text and 'private-' not in text
    if code:
        assert not out.getvalue()
    else:
        assert not err.getvalue()
    return text


def test_project_indices_and_missing_scope_are_not_silently_reassigned(tmp_path):
    for name in ('private-A', 'private-B'):
        (tmp_path / name / '.ccb').mkdir(parents=True)
        ensure_project_identity(tmp_path / name)
    args = ('--project', 'private-A', '--project', 'private-missing', '--project', 'private-B', 'doctor')
    for suffix in [('storage', '--allocated'), ('resources',)]:
        payload = json.loads(run(tmp_path, *args, *suffix, '--json'))
        assert payload['schema_version'] == 2 and payload['coverage'] == 'partial'
        assert payload['errors_by_reason']['invalid_project_path'] == 1
        assert {'project_1', 'project_3'} <= payload['by_project'].keys()
        assert 'project_2' not in payload['by_project']
        if suffix == ('resources',):
            for key in ('project_1', 'project_3'):
                assert payload['by_project'][key]['coverage'] == 'complete'
                assert payload['by_project'][key]['errors_by_reason'] == {}
        assert 'project=project_3' in run(tmp_path, *args, *suffix)


def test_global_does_not_implicitly_add_project(tmp_path, monkeypatch):
    import resource_usage.global_roots as roots

    (tmp_path / '.ccb').mkdir()
    (tmp_path / '.ccb' / 'private-cwd').write_bytes(b'x' * 512)
    monkeypatch.setattr(roots, 'discover_global_roots', lambda: ({}, {}))
    args = ('doctor', 'storage', '--global', '--allocated', '--json')
    only = json.loads(run(tmp_path, *args))
    assert only['scope'] == 'global' and 'project_1' not in only['by_project']
    assert only['rebuildable_cache'] == []
    combined = json.loads(run(tmp_path, '--project', '.', *args))
    assert combined['by_project']['project_1']['logical_bytes'] == 512


def test_disk_distinguishes_same_agent_in_cli(tmp_path):
    for name in ('private-A', 'private-B'):
        workspace = tmp_path / name / '.ccb/workspaces/lab'
        workspace.mkdir(parents=True)
        (workspace / 'private-output').write_bytes(b'keep')
        cache = tmp_path / name / '.ccb/agents/lab/provider-state/codex/home/.cache'
        cache.mkdir(parents=True)
        (cache / 'private-cache').write_bytes(b'cache')
    text = run(tmp_path, '--project', 'private-A', '--project', 'private-B', 'doctor', 'storage', '--allocated')
    assert 'agent=project_1:lab ' in text and 'agent=project_2:lab ' in text
    payload = json.loads(run(tmp_path, '--project', 'private-A', '--project', 'private-B',
                             'doctor', 'storage', '--allocated', '--json'))
    assert [(row['project'], row['agent'], row['provider'], row['logical_bytes'])
            for row in payload['rebuildable_cache']] == [
        ('project_1', 'lab', 'codex', 5), ('project_2', 'lab', 'codex', 5),
    ]


def test_preview_before_context_and_no_fallback_to_execution(tmp_path):
    root = tmp_path / 'private-stopped'
    (root / '.ccb').mkdir(parents=True)
    ensure_project_identity(root)
    cache = PathLayout(root).agent_provider_state_dir('agent1', 'gemini') / 'home/.npm/_cacache/private-data'
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b'keep')
    before = set(root.rglob('*'))
    args = ('--project', root.name, 'cleanup', '--dry-run')
    payload = json.loads(run(tmp_path, *args, '--json'))
    assert payload['blocked'] is False and payload['candidate_count'] == 1
    assert 'candidate_count=1' in run(tmp_path, *args)
    run(tmp_path, *args, '--legacy-provider-caches', code=2)
    run(tmp_path, '--project', 'private-missing', 'cleanup', '--dry-run', code=1)
    assert set(root.rglob('*')) == before and cache.read_bytes() == b'keep'
