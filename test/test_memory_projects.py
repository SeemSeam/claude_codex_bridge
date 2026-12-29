"""Panel authorization, process ownership and dispatch-idle accounting."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import threading

import pytest

from agents.models import AgentRuntime, AgentState
from ccbd.services.registry import AgentRegistry
from cli.models import ParsedConfigUiCommand
from cli.services.config_ui import prepare_config_ui
from mobile_gateway.project_registry import publish_mobile_gateway_project
from project.identity_store import ensure_project_identity, load_project_identity
from resource_usage import memory
from storage.paths import PathLayout
from test_ccbd_registry import _config
from test_config_ui_memory import _context, _http_request, _isolate_home, _json_request
from test_resource_multi_memory import Processes


_URL = '/api/resources/memory-projects'


def _make_trusted_project(root):
    (root / '.ccb').mkdir(parents=True, exist_ok=True)
    ensure_project_identity(root)
    return root


@contextmanager
def _panel(root, **options):
    handle = prepare_config_ui(_context(root), ParsedConfigUiCommand(project=None, port=0), **options)
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()
    try:
        yield handle.url
    finally:
        handle.close()
        thread.join(timeout=3)
    assert not thread.is_alive()


@pytest.fixture
def projects(tmp_path, monkeypatch):
    _isolate_home(monkeypatch, tmp_path)
    monkeypatch.delenv('CCB_HISTORY_PROJECTS', raising=False)
    directory = tmp_path / 'registry'
    directory.mkdir()
    monkeypatch.setenv('CCB_MOBILE_HOST_STATE_HOME', str(directory))
    current, other = [_make_trusted_project(tmp_path / name) for name in ('one', 'two')]
    (current / '.ccb/ccb.config').write_text('worker:omp\n', encoding='utf-8')
    publish_mobile_gateway_project(project_id=load_project_identity(other).project_id, project_root=other,
                                   ccbd_socket_path=other / 'ccbd.sock', registry_path=directory / 'projects.json')
    source = Processes({10: (1, 'node'), 20: (1, 'bun'), 21: (20, 'private-child')})
    monkeypatch.setattr(memory, '_native_source', lambda: source)
    return current, other, source


def _record(root, pid, **fields):
    path = root / '.ccb/agents/worker/runtime.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    record = dict(schema_version=2, record_type='agent_runtime', project_id=load_project_identity(root).project_id,
                  agent_name='worker', provider='omp', managed_by='ccbd', state='idle', queue_depth=0,
                  runtime_pid=pid, desired_state='mounted', health='healthy', session_id='private-session',
                  dispatch_idle_since=(datetime.now(timezone.utc) - timedelta(minutes=42)).isoformat())
    path.write_text(json.dumps({**record, **fields}), encoding='utf-8')
    return path


def _sample(url, scope='current', status=200):
    code, _, data = _json_request(url, _URL, method='POST', payload={'scope': scope})
    assert code == status, data
    return data


def _capability(url):
    return _json_request(url, '/api/config', method='GET')[2]['memory_scope']


def test_registered_scope_is_one_shot_read_only_and_does_not_grant_storage_access(projects):
    current, other, source = projects
    local = _record(current, 10)
    remote = _record(other, 20, state='busy')
    stamps = [p.stat().st_mtime_ns for p in (local, remote)]
    with _panel(current) as url:
        assert _capability(url) == 'registered'
        assert not source.sampled
        assert _sample(url)['pss_bytes'] == 30
        assert source.sampled == [10]
        source.sampled.clear()
        report = _sample(url, 'registered')
        assert sorted(source.sampled) == [10, 20, 21]
        assert report['pss_bytes'] == 153 and report['swap_pss_bytes'] == 51
        agents = {p['label']: p['by_agent']['worker'] for p in report['by_project'].values()}
        assert agents['one']['dispatch'] == 'idle' and agents['one']['idle_seconds'] // 60 == 42
        assert agents['two']['dispatch'] == 'busy' and 'idle_seconds' not in agents['two']
        assert agents['two']['pss_bytes'] == 123
        encoded = json.dumps(report)
        for private in (str(current.parent), load_project_identity(other).project_id, 'private-session',
                        'private-child', 'runtime_pid', '"pid"'):
            assert private not in encoded
        assert _sample(url)['pss_bytes'] == 30
        assert [p.stat().st_mtime_ns for p in (local, remote)] == stamps
        storage = _json_request(url, '/api/storage/summary', method='GET')[2]
        assert storage['by_agent']['worker']['bytes'] == local.stat().st_size
        assert _http_request(url, '/api/storage/summary', raw_query_suffix='project=other')[0] == 400


def test_scope_ignores_unverified_roots_and_counts_conflicts_once(projects):
    current, other, source = projects
    _record(current, 10)
    _record(other, 10)
    with _panel(current) as url:
        conflict = _sample(url, 'registered')
        assert source.sampled == [10] and conflict['by_role']['unattributed']['pss_bytes'] == 30
        assert all(not p['by_agent'] for p in conflict['by_project'].values())
        _record(other, 99)
        report = _sample(url, 'registered')
        missing = next(p for p in report['by_project'].values() if p['label'] == 'two')
        assert missing['coverage'] == 'partial' and not missing['by_agent'] and missing['pss_bytes'] is None
        source.platform = 'macos'
        mac = _sample(url)
        assert mac['footprint_bytes'] == 40 and mac['pss_bytes'] is None


def test_idle_requires_healthy_mounted_dispatch_and_does_not_invent_durations(projects):
    current, _, _source = projects
    with _panel(current) as url:
        for fields, expected in [({'queue_depth': 2}, 'queued'), ({'state': 'busy'}, 'busy'),
                                 ({'queue_depth': False}, None), ({'health': 'degraded'}, None),
                                 ({'desired_state': 'stopped'}, None), ({'managed_by': None}, None),
                                 ({'health': 'restored', 'dispatch_idle_since': None}, 'idle'),
                                 ({'dispatch_idle_since': '2099-10-01T00:00:00Z'}, 'idle'),
                                 ({'dispatch_idle_since': '2020-01-01T00:00:00Z',
                                   'started_at': '2021-01-01T00:00:00Z'}, 'idle')]:
            _record(current, 10, **fields)
            agent = _sample(url)['by_project']['project_1']['by_agent']['worker']
            assert agent.get('dispatch') == expected and 'idle_seconds' not in agent


def test_scope_rejects_client_roots_cross_origin_and_duplicate_keys(projects):
    current, other, source = projects
    _record(current, 10)
    with _panel(current) as url:
        for body in ({}, {'scope': 'all'}, {'scope': 'registered', 'path': str(other)}):
            assert _http_request(url, _URL, method='POST', payload=body)[0] == 422
        for opts, status in (({'include_token': False}, 403), ({'token': 'wrong'}, 403),
                             ({'headers': {'Origin': 'https://other.invalid'}}, 403),
                             ({'raw_query_suffix': 'project=other'}, 400),
                             ({'include_json_content_type': False}, 415)):
            assert _http_request(url, _URL, method='POST', payload={'scope': 'registered'}, **opts)[0] == status
        assert _http_request(url, _URL, method='POST', body=b'{"scope":"current","scope":"registered"}')[0] == 400
        _sample(url, 'configured', 409)
        assert not source.sampled


@pytest.mark.parametrize('injected', [True, False])
def test_fixed_tokens_cannot_expand_scope(projects, monkeypatch, injected):
    current, other, source = projects
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', str(other))
    options = {'token': 'fixed'} if injected else {}
    if not injected:
        (current / '.ccb/ccb.config').write_text('version = 2\nentry_window = "main"\n[windows]\nmain = "worker:omp"\n'
                                                 '[config_ui]\ntoken_env = "CCB_MEMORY_TEST_TOKEN"\n', encoding='utf-8')
        monkeypatch.setenv('CCB_MEMORY_TEST_TOKEN', 'stable-secret')
    _record(other, 20)
    with _panel(current, **options) as url:
        assert _capability(url) == 'current'
        _sample(url, 'configured', 409)
        _sample(url, 'registered', 409)
        assert not source.sampled


def test_configured_scope_stays_bound_to_directories(projects, monkeypatch):
    current, other, source = projects
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', str(other))
    _record(other, 20)
    with _panel(current) as url:
        assert _capability(url) == 'configured'
        _sample(url, 'registered', 409)
        assert _sample(url, 'configured')['pss_bytes'] == 123
        source.sampled.clear()
        (other / '.ccb').rename(other / 'old')
        _make_trusted_project(other)
        _record(other, 20)
        result = _sample(url, 'configured')
        assert result['coverage'] == 'partial' and result['excluded_count'] == 1
        assert not source.sampled
        (current / '.ccb').rename(current / 'old')
        _make_trusted_project(current)
        _sample(url, 'current', 409)


def test_dispatch_time_survives_heartbeats_reload_and_resets_on_work_and_rebind(tmp_path, monkeypatch):
    clock = datetime(2026, 4, 22, 0, 1, tzinfo=timezone.utc)

    class Clock:
        @staticmethod
        def now(tz):
            return clock.astimezone(tz)

    monkeypatch.setattr('ccbd.services.registry.datetime', Clock)
    layout = PathLayout(tmp_path / 'repo')
    registry = AgentRegistry(layout, _config())
    initial = AgentRuntime(agent_name='demo', state=AgentState.IDLE, pid=123, started_at='2026-04-22T00:00:00Z',
                           last_seen_at='2026-04-22T00:00:01Z', runtime_ref='tmux:%1', session_ref='session-1',
                           workspace_path=str(layout.workspace_path('demo')), project_id='proj-1',
                           backend_type='pane-backed', queue_depth=0, socket_path=None, health='healthy',
                           provider='codex', runtime_root=str(layout.agent_provider_runtime_dir('demo', 'codex')))
    first = registry.upsert(initial)
    assert first.dispatch_idle_since == clock.isoformat()
    clock += timedelta(minutes=20)
    writes = registry._runtime_store.save_count
    pulse = registry.upsert(replace(initial, last_seen_at=clock.isoformat()))
    assert pulse.dispatch_idle_since == first.dispatch_idle_since and registry._runtime_store.save_count == writes
    assert AgentRegistry(layout, _config()).get('demo').dispatch_idle_since == first.dispatch_idle_since
    for fields in ({'queue_depth': 1}, {'state': AgentState.BUSY}):
        assert registry.upsert(replace(pulse, **fields)).dispatch_idle_since is None
        clock += timedelta(minutes=1)
        assert registry.upsert(pulse).dispatch_idle_since == clock.isoformat()
    clock += timedelta(minutes=1)
    rebound = registry.upsert_authority(replace(pulse, runtime_generation=2, pid=456))
    assert rebound.dispatch_idle_since == clock.isoformat()
    registry._runtime_store.save(replace(rebound, dispatch_idle_since=None))
    legacy = AgentRegistry(layout, _config())
    assert legacy.upsert(replace(rebound, last_seen_at=clock.isoformat())).dispatch_idle_since is None
    assert legacy._runtime_store.save_count == 0
