"""End-to-end boundaries for hierarchical review, pinning and confirmed removal."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import threading
import time

import pytest

from cli.services import storage_tree
import mobile_gateway.project_registry as registry
from project.identity_store import load_project_identity
from test_config_ui_cleanup_selection import _http_request, _isolate_home, _json_request
from test_history_native import _native_files
from test_history_projects import _start_ui, _stop_ui
from test_resource_cleanup_selection import _file

pytestmark = pytest.mark.skipif(sys.platform not in ('linux', 'darwin'), reason='safe unlink platform')
_BASE = '/api/storage/tree/'
_CLEAR = {'mode': 'clear_all', 'retention_days': 0, 'keep_last': 0}
_MANUAL = {'mode': 'manual', 'retention_days': 0, 'keep_last': 1}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.delenv('CCB_HISTORY_PROJECTS', raising=False)
    monkeypatch.setenv('CCB_MOBILE_HOST_STATE_HOME', str(tmp_path / 'registry'))


@contextmanager
def _panel(root, **options):
    handle, thread = _start_ui(root, **options)
    try:
        yield handle.url
    finally:
        _stop_ui(handle, thread)


def _post(url, action, body=None, *, status=200):
    code, _, result = _json_request(url, _BASE + action, payload={} if body is None else body)
    assert code == status, (code, result)
    return result


def _review(url, scan, *items, status=200):
    return _post(url, 'review', {'scan_id': scan['scan_id'], 'ids': [i['id'] for i in items]}, status=status)


def _execute(url, plan, *, confirm=True, clear=False, status=200):
    return _post(url, 'execute', {'token': plan['token'], 'confirm': confirm, 'confirm_clear_all': clear}, status=status)


def _items(scan, key='current', agent='worker', *, status='eligible'):
    project = next(p for p in scan['projects'] if p['key'] == key)
    row = next(a for a in project['agents'] if a['name'] == agent)
    return [item for item in row['items'] if status is None or item['status'] == status]


def _data(root: Path, agent='worker'):
    files = _native_files(root, 'omp', datetime.now(timezone.utc), agent=agent)
    base = root / '.ccb' / 'agents' / agent
    files['cache'] = _file(base / 'provider-state/claude/home/.cache/claude/test-data')
    files['log'] = _file(base / 'provider-runtime/codex/pane-crash-old.log')
    ts = time.time() - 86400 * 30
    os.utime(files['log'], (ts, ts))
    return files


def test_overview_is_inventory_only_and_plan_cannot_expand(tmp_path, monkeypatch):
    first = _data(tmp_path)
    other = _data(tmp_path, 'peer')
    previews = []
    real = storage_tree.HistoryManager.tree_preview

    def preview(self, agent, policy):
        previews.append(agent)
        return real(self, agent, policy)

    monkeypatch.setattr(storage_tree.HistoryManager, 'tree_preview', preview)
    monkeypatch.setattr(storage_tree.HistoryManager, 'scan', lambda self: pytest.fail('unexpected prescreen'))
    with _panel(tmp_path) as url:
        with monkeypatch.context() as guard:
            guard.setattr(storage_tree, 'review_agent_caches', lambda *a, **kw: pytest.fail('unexpected review'))
            inventory = _post(url, 'overview')
        agents = {a['name']: a for a in inventory['projects'][0]['agents']}
        assert not previews and all(not a['items'] for a in agents.values())
        assert agents['peer']['allocated_bytes'] and agents['worker']['allocated_bytes']
        body = {'targets': [agents['worker']['target']], 'policy': {}}
        scoped = _post(url, 'plan', body)
        assert previews == ['worker']
        assert [a['name'] for a in scoped['projects'][0]['agents']] == ['worker']
        assert {i['kind'] for i in _items(scoped)} == {'history', 'cache', 'log'}
        plan = _review(url, scoped, *_items(scoped))
        _post(url, 'overview')
        _execute(url, plan, status=409)
        _post(url, 'plan', body, status=409)
        _post(url, 'plan', {**body, 'targets': []}, status=422)
        _post(url, 'plan', {**body, 'targets': ['../peer']}, status=409)
        assert first['first'].exists() and other['first'].exists()


def test_exact_cross_project_scope_and_no_unreviewed_removal(tmp_path, monkeypatch):
    a, b = tmp_path / 'alpha', tmp_path / 'beta'
    first = _data(a)
    same = _data(b)
    peer = _data(a, 'peer')
    shared = _file(a / '.ccb/shared-cache/gemini/keep')
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', str(b))
    with _panel(a) as url:
        scan = _post(url, 'scan')
        assert scan['allocated_bytes'] >= sum(p['allocated_bytes'] for p in scan['projects']) > 0
        assert all(x not in json.dumps(scan) for x in (str(tmp_path), 'sid-first', 'private-prompt', 'digest', 'fingerprint'))
        rows = _items(scan, status=None)
        assert any(r['latest'] and r['status'] != 'eligible' for r in rows)
        assert any(r['current'] and r['status'] != 'eligible' for r in rows)
        picked = [r for r in _items(scan) if r['kind'] != 'history']
        assert {r['kind'] for r in picked} == {'log', 'cache'}
        history = min((r for r in _items(scan, 'p1') if r['kind'] == 'history'), key=lambda r: r['modified_at'])
        _review(url, scan, history, history, status=422)
        _review(url, scan, next(r for r in rows if r['current']), status=422)
        plan = _review(url, scan, *picked, history)
        expected = sum(path.stat().st_size for path in (first['log'], first['cache'], same['first']))
        assert plan['projects'] == plan['agents'] == 2
        assert plan['count'] == 3 and plan['logical_bytes'] == expected
        _post(url, 'cancel', {'token': plan['token']})
        _execute(url, plan, status=409)
        assert all(p.exists() for group in (first, same, peer) for p in group.values())
        plan = _review(url, scan, *picked, history)
        result = _execute(url, plan)
        assert not result['partial'] and result['deleted_bytes'] == expected and result['deleted_count'] == 3
        _execute(url, plan, status=409)
        assert not first['cache'].exists() and not first['log'].exists() and not same['first'].exists()
        assert all(p.exists() for p in [shared, *peer.values(), first['first'], same['cache'], same['log'],
                                        same['middle'], same['latest'], same['bound']])


def test_policy_narrowing_pin_and_danger_confirmation(tmp_path):
    files = _data(tmp_path)
    with _panel(tmp_path) as url:
        scan = _post(url, 'scan', _MANUAL)
        items = sorted(_items(scan), key=lambda row: row['modified_at'])
        assert len(items) == 2 and all(row['kind'] == 'history' for row in items)
        plan = _review(url, scan, items[0])
        policy = {'mode': 'age', 'retention_days': 90, 'keep_last': 1}
        narrower = _post(url, 'scan', policy)
        assert [i['id'] for i in _items(narrower) if i['kind'] == 'history'] == [items[0]['id']]
        _execute(url, plan, status=409)
        _review(url, narrower, items[1], status=422)
        _post(url, 'pin', {'scan_id': narrower['scan_id'], 'id': items[0]['id'], 'pinned': True})
        _review(url, narrower, items[0], status=409)
        scan = _post(url, 'scan', _CLEAR)
        assert _items(scan, status='pinned')[0]['id'] == items[0]['id']
        all_rows = _items(scan)
        assert len(all_rows) == 2
        assert _review(url, scan, all_rows[0], status=422)['error'] == 'history_incomplete_selection'
        plan = _review(url, scan, *all_rows)
        assert plan['latest_count'] == 1
        _execute(url, plan, status=422)
        _execute(url, plan, clear=True, status=409)
        assert all(p.exists() for p in files.values())
        result = _execute(url, _review(url, scan, *all_rows), clear=True)
        assert result['deleted_count'] == 2 and not result['partial']
        assert all(files[k].exists() for k in ('first', 'bound', 'log', 'cache'))
        assert not files['latest'].exists() and not files['middle'].exists()


def test_clear_all_cannot_become_complete_by_drift(tmp_path):
    files = _data(tmp_path)
    with _panel(tmp_path) as url:
        scan = _post(url, 'scan', _CLEAR)
        oldest, *others = sorted(_items(scan), key=lambda row: row['modified_at'])
        assert not oldest['latest'] and any(row['latest'] for row in others)
        files['first'].rename(tmp_path / 'moved')
        assert _review(url, scan, *others, status=422)['error'] == 'history_incomplete_selection'
        assert files['middle'].exists() and files['latest'].exists()


def test_expiry_selection_drift_and_partial_execution(tmp_path, monkeypatch):
    a, b = tmp_path / 'one', tmp_path / 'two'
    left = _data(a)
    right = _data(b)
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', str(b))
    with _panel(a) as url:
        scan = _post(url, 'scan')
        cache = next(i for i in _items(scan) if i['kind'] == 'cache')
        with monkeypatch.context() as clock:
            clock.setattr(storage_tree, 'PREVIEW_TTL_SECONDS', 0)
            assert _review(url, scan, cache, status=409)['error'] == 'preview_expired'
        _execute(url, _review(url, scan, cache), confirm=1, status=422)
        plan = _review(url, scan, cache)
        with monkeypatch.context() as clock:
            clock.setattr(storage_tree, 'time', type('Expired', (), {'monotonic': lambda: float('inf')}))
            assert _execute(url, plan, status=409)['error'] == 'preview_expired'
        _execute(url, plan, status=409)
        assert left['cache'].exists()
        left['cache'].write_bytes(b'changed')
        _review(url, scan, cache, status=409)
        plan = _review(url, scan, *(i for k in ('current', 'p1') for i in _items(scan, k) if i['kind'] == 'history'))
        left['first'].touch()
        outcome = _execute(url, plan)
        assert outcome['partial'] and outcome['skipped_count'] == outcome['deleted_count'] == 2
        assert left['first'].exists() and left['middle'].exists() and not right['middle'].exists()
        assert right['bound'].exists() and right['latest'].exists()


def test_active_peer_blocks_only_its_project_even_after_review(tmp_path, monkeypatch):
    a, b = tmp_path / 'one', tmp_path / 'two'
    left, right = _data(a), _data(b)
    _data(a, 'peer')
    peer = a / '.ccb/agents/peer/runtime.json'
    state = {
        'schema_version': 2, 'record_type': 'agent_runtime', 'project_id': load_project_identity(a).project_id,
        'agent_name': 'peer', 'managed_by': 'ccbd', 'state': 'stopped', 'desired_state': 'stopped',
        'pane_state': None, 'lifecycle_state': 'stopped', 'queue_depth': 0, 'pid': None, 'runtime_pid': None,
    }
    peer.write_text(json.dumps(state))
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', str(b))
    with _panel(a) as url:
        scan = _post(url, 'scan', _MANUAL)
        assert _items(scan) and _items(scan, agent='peer')
        plan = _review(url, scan, *_items(scan), *_items(scan, 'p1'))
        peer.write_text(json.dumps(dict(state, state='running')))
        outcome = _execute(url, plan)
        assert outcome['issues'] == ['active'] and outcome['skipped_count'] == outcome['deleted_count'] == 2
        assert all(path.exists() for path in left.values()) and not right['first'].exists()
        scan = _post(url, 'scan')
        assert not _items(scan) and not _items(scan, agent='peer') and _items(scan, 'p1')
        assert next(p for p in scan['projects'] if p['key'] == 'current')['issue'] == 'active'


def test_peer_started_during_history_lock_acquisition(tmp_path, monkeypatch):
    from cli.services import agent_history_cleanup

    files = _data(tmp_path)
    _data(tmp_path, 'peer')
    acquire = agent_history_cleanup.file_lock

    @contextmanager
    def peer_started(path):
        with acquire(path):
            (tmp_path / '.ccb/agents/peer/hibernation.json').write_text('{}')
            yield

    with _panel(tmp_path) as url:
        scan = _post(url, 'scan', _MANUAL)
        plan = _review(url, scan, *_items(scan))
        monkeypatch.setattr(agent_history_cleanup, 'file_lock', peer_started)
        outcome = _execute(url, plan)
        assert outcome['issues'] == ['active'] and outcome['deleted_count'] == 0
        assert all(p.exists() for p in files.values())


def test_only_saved_policy_refreshes_reminders_and_snooze_never_deletes(tmp_path, monkeypatch):
    files = _data(tmp_path)
    notices = storage_tree.storage_reminders
    with files['cache'].open('ab') as f:
        f.truncate(2**30 + 1)
    seen = []
    original = notices.panel_reminder

    def record(roots, logical_bytes):
        seen.append(logical_bytes)
        return original(roots, logical_bytes)

    monkeypatch.setattr(notices, 'panel_reminder', record)
    with _panel(tmp_path) as url:
        scan = _post(url, 'scan')
        assert scan['reminder'] in ('large', 'low')
        _post(url, 'scan', _MANUAL)
        _post(url, 'scan', _CLEAR)
        _post(url, 'scan', {'mode': 'count', 'retention_days': 0, 'keep_last': 1})
        assert seen == [sum(row['size_bytes'] for row in _items(scan))]
        _post(url, 'snooze')
        assert _post(url, 'scan')['reminder'] is None
        assert all(path.exists() for path in files.values())


def test_pin_and_cleanup_invalidate_saved_estimate_even_in_manual_mode(tmp_path):
    files = _data(tmp_path)
    state = storage_tree.storage_reminders.state_path()

    def estimate():
        return json.loads(state.read_text())['candidates']['logical_bytes']

    with _panel(tmp_path) as url:
        _post(url, 'scan')
        assert estimate() > 0
        scan = _post(url, 'scan', _MANUAL)
        first = min(_items(scan), key=lambda row: row['modified_at'])
        _post(url, 'pin', {'scan_id': scan['scan_id'], 'id': first['id'], 'pinned': True})
        assert estimate() == 0
        _post(url, 'scan')
        assert estimate() > 0
        scan = _post(url, 'scan', _MANUAL)
        _execute(url, _review(url, scan, *_items(scan)))
        assert estimate() == 0 and not files['middle'].exists() and files['first'].exists()


def test_settings_invalidate_review_and_never_save_a_destructive_mode(tmp_path):
    files = _data(tmp_path)
    policy = {'mode': 'count', 'keep_last': 3, 'retention_days': 0}
    opts = {'auto_check': False, 'threshold_gb': 8}
    with _panel(tmp_path) as url:
        scan = _post(url, 'scan')
        plan = _review(url, scan, *_items(scan))
        _post(url, 'settings', {**opts, **policy})
        _execute(url, plan, status=409)
        for invalid in (_CLEAR, _MANUAL):
            _post(url, 'settings', {**opts, **invalid}, status=422)
    with _panel(tmp_path) as url:
        scan = _post(url, 'scan')
        assert scan['policy'] == policy and not scan['auto_check'] and scan['threshold_gb'] == 8
        assert all(path.exists() for path in files.values())


def test_drift_before_review_and_anchor_swap_after_review(tmp_path):
    root = tmp_path / 'one'
    files = _data(root)
    with _panel(root) as url:
        scan = _post(url, 'scan', _MANUAL)
        files['first'].touch()
        _review(url, scan, *_items(scan), status=409)
        scan = _post(url, 'scan')
        plan = _review(url, scan, *_items(scan))
        root.rename(tmp_path / 'former')
        others = _data(root)
        result = _execute(url, plan)
        assert result['partial'] and result['deleted_count'] == 0
        assert all(p.exists() for p in others.values())
        assert all((tmp_path / 'former' / p.relative_to(root)).exists() for p in files.values())


def test_registry_opt_in_and_origin_validation(tmp_path, monkeypatch):
    a, b = tmp_path / 'one', tmp_path / 'two'
    local = _data(a)
    other = _data(b)
    directory = tmp_path / 'registry'
    directory.mkdir()
    registry.publish_mobile_gateway_project(project_id=load_project_identity(b).project_id, project_root=b,
                                            ccbd_socket_path=b / 'ccbd.sock', registry_path=directory / 'projects.json')
    assert not (b / 'ccbd.sock').exists()
    with pytest.raises(ValueError):
        registry.load_mobile_gateway_project_registry()
    with _panel(a, token='fixed-token') as url:
        _post(url, 'authorize', status=409)
        assert not _post(url, 'scan')['can_authorize']
    with _panel(a) as url:
        scan = _post(url, 'scan')
        assert scan['can_authorize'] and len(scan['projects']) == 1
        assert _http_request(url, _BASE + 'authorize', payload={}, headers={'Origin': 'https://other.invalid'})[0] == 403
        assert _http_request(url, _BASE + 'scan', body=b'{"mode":0,"mode":1}')[0] == 400
        _post(url, 'authorize', {'path': str(b)}, status=422)
        _post(url, 'authorize')
        plan = _post(url, 'scan')
        assert {p['label'] for p in plan['projects']} == {'one', 'two'}
        _review(url, scan, _items(scan)[0], status=409)
        overview = _post(url, 'overview')
        stopped = next(p for p in overview['projects'] if p['label'] == 'two')
        worker = next(a for a in stopped['agents'] if a['name'] == 'worker')
        scoped = _post(url, 'plan', {'targets': [worker['target']], 'policy': {}})
        cache = next(i for i in _items(scoped, stopped['key']) if i['kind'] == 'cache')
        assert _execute(url, _review(url, scoped, cache))['deleted_count'] == 1
        assert not other['cache'].exists() and other['bound'].exists()
        assert local['cache'].exists()


def test_panel_registry_includes_user_projects_after_stale_records(tmp_path, monkeypatch):
    current, remote = tmp_path / 'current', tmp_path / 'remote'
    _data(current)
    _data(remote)
    monkeypatch.delenv('CCB_MOBILE_HOST_STATE_HOME')
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'isolated'))
    path = tmp_path / '.local/state/ccb/mobile/projects.json'
    path.parent.mkdir(parents=True)
    registry.publish_mobile_gateway_project(project_id=load_project_identity(remote).project_id, project_root=remote,
                                            ccbd_socket_path=remote / 'ccbd.sock', registry_path=path)
    data = json.loads(path.read_text())
    data['projects'][:0] = [{'project_id': f'{i:064x}', 'project_root': str(tmp_path / f'gone{i}')} for i in range(80)]
    data['projects'].append({'project_id': 'f' * 64, 'project_root': str(current)})
    path.write_text(json.dumps(data))
    with _panel(current) as url:
        assert len(_post(url, 'overview')['projects']) == 1
        _post(url, 'authorize')
        assert {p['label'] for p in _post(url, 'overview')['projects']} == {'current', 'remote'}
    data['projects'][-2]['project_id'] = 'a' * 64
    path.write_text(json.dumps(data))
    with _panel(current) as url:
        _post(url, 'authorize')
        assert [p['key'] for p in _post(url, 'overview')['projects']] == ['current']


def test_registry_merges_only_safe_unambiguous_projects(tmp_path, monkeypatch):
    monkeypatch.delenv('CCB_MOBILE_HOST_STATE_HOME')
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_STATE_HOME', str(tmp_path / 'xdg'))
    current, a, b = (tmp_path / name for name in ('current', 'one', 'two'))
    for project in (current, a, b):
        _data(project)
    xdg = tmp_path / 'xdg/ccb/mobile/projects.json'
    default = tmp_path / '.local/state/ccb/mobile/projects.json'
    for path, projects in ((xdg, (a,)), (default, (a, b))):
        path.parent.mkdir(parents=True)
        for root in projects:
            registry.publish_mobile_gateway_project(project_id=load_project_identity(root).project_id,
                                                    project_root=root, ccbd_socket_path=root / 'ccbd.sock',
                                                    registry_path=path)

    def labels():
        with _panel(current) as url:
            _post(url, 'authorize')
            return sorted(p['label'] for p in _post(url, 'overview')['projects'])

    xdg.parent.chmod(0o775)
    assert labels() == ['current', 'one', 'two']
    data = json.loads(xdg.read_text())
    data['projects'][0]['project_id'] = 'f' * 64
    xdg.write_text(json.dumps(data))
    assert labels() == ['current', 'two']
    default.chmod(0o666)
    assert labels() == ['current']
    default.chmod(0o600)
    monkeypatch.setenv('CCB_MOBILE_HOST_STATE_HOME', str(xdg.parent))
    assert labels() == ['current']


def test_registry_scope_keeps_late_projects_and_rejects_conflicting_identities(tmp_path):
    from project.identity_store import PROJECT_IDENTITY_FILENAME, ensure_project_identity
    from resource_usage.scope import MAX_PROJECTS

    current = tmp_path / 'current'
    _data(current)
    entries = []
    for index in range(MAX_PROJECTS + 2):
        root = tmp_path / f'repo{index}'
        (root / '.ccb').mkdir(parents=True)
        identity = ensure_project_identity(root)
        entries.append({'project_root': str(root), 'project_id': identity.project_id})
    first = tmp_path / 'repo0/.ccb' / PROJECT_IDENTITY_FILENAME
    (root / '.ccb' / PROJECT_IDENTITY_FILENAME).write_bytes(first.read_bytes())
    entries[-1]['project_id'] = entries[0]['project_id']
    path = tmp_path / 'registry/projects.json'
    path.parent.mkdir()
    path.write_text(json.dumps({'record_type': registry.HOST_PROJECT_REGISTRY_RECORD_TYPE,
                                'schema_version': 1, 'projects': entries}))
    path.chmod(0o600)
    with _panel(current) as url:
        _post(url, 'authorize')
        labels = {p['label'] for p in _post(url, 'overview')['projects']}
        assert labels == {'current'} | {f'repo{i}' for i in range(1, MAX_PROJECTS + 1)}


def test_competing_review_is_rejected_during_execute(tmp_path, monkeypatch):
    files = _data(tmp_path)
    started, proceed = threading.Event(), threading.Event()
    original = storage_tree.execute_agent_cache

    def paused(*args):
        started.set()
        assert proceed.wait(3)
        return original(*args)

    monkeypatch.setattr(storage_tree, 'execute_agent_cache', paused)
    with _panel(tmp_path) as url:
        scan = _post(url, 'scan')
        cache = next(i for i in _items(scan) if i['kind'] == 'cache')
        plan = _review(url, scan, cache)
        outcome = []
        thread = threading.Thread(target=lambda: outcome.append(_execute(url, plan)))
        thread.start()
        try:
            assert started.wait(2)
            assert _review(url, scan, cache, status=409)['error'] == 'busy'
            assert files['cache'].exists()
        finally:
            proceed.set()
            thread.join(3)
        assert outcome[0]['deleted_count'] == 1 and not files['cache'].exists()
