"""Residency of the Config Control: the panel request, the editor draft, and the switch guard."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
import shutil
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

import pytest

from agents.config_loader import validate_project_config
from ccbd.socket_client import CcbdClientError
import cli.services.config_ui as config_ui_module
from cli.models import ParsedConfigUiCommand
from cli.services import daemon as daemon_module
from cli.services.config_ui import config_ui_provider_capabilities, prepare_config_ui
from cli.services.config_ui_residency import (
    ResidencyDaemonUnavailable,
    request_project_residency,
    residency_request_parameters,
    residency_restart_changes,
    residency_switch_blockers,
    residency_switch_suspects,
    sanitize_residency_payload,
)
from provider_backends.residency import policy
from storage.paths import PathLayout

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='residency workers exist on Linux only')

_TOKEN = 'residency-token'

_EXISTING_CONFIG = 'version = 2\nentry_window = "main"\n\n[windows]\nmain = "coder:pi"\n'
_AUTO_CONFIG = _EXISTING_CONFIG + '\n[residency]\ndefault_mode = "auto"\n'
_ALWAYS_CONFIG = _EXISTING_CONFIG + '\n[residency]\ndefault_mode = "always"\n'


def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / 'isolated-home'
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('XDG_STATE_HOME', str(home / '.local' / 'state'))
    monkeypatch.setenv('XDG_CACHE_HOME', str(home / '.cache'))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(home / '.config'))


def _project(tmp_path: Path, config: str | None) -> tuple[Path, PathLayout]:
    project_root = tmp_path / 'repo'
    (project_root / '.ccb').mkdir(parents=True)
    if config is not None:
        (project_root / '.ccb' / 'ccb.config').write_text(config, encoding='utf-8')
    return project_root, PathLayout(project_root)


def _context(project_root: Path, paths: PathLayout):
    return SimpleNamespace(project=SimpleNamespace(project_root=project_root), paths=paths)


@contextmanager
def _server(tmp_path: Path, context, **kwargs):
    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>residency</title>', encoding='utf-8')
    handle = prepare_config_ui(
        context,
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token=_TOKEN,
        idle_timeout_s=5.0,
        **kwargs,
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()
    try:
        yield handle
    finally:
        handle.close()
        thread.join(timeout=3)
    assert not thread.is_alive()


def _call(handle, path: str, *, method: str = 'GET', payload: dict[str, object] | None = None,
          token: str | None = _TOKEN) -> tuple[int, dict[str, object]]:
    parsed = urlparse(handle.url)
    url = f'{parsed.scheme}://{parsed.netloc}{path}'
    if token is not None:
        url += f'?{urlencode({"token": token})}'
    data = None if payload is None else json.dumps(payload).encode('utf-8')
    headers = {'Origin': f'{parsed.scheme}://{parsed.netloc}'} if method == 'POST' else {}
    if data is not None:
        headers['Content-Type'] = 'application/json'
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=3) as response:
            status, body = response.status, response.read()
    except HTTPError as exc:
        status, body = exc.code, exc.read()
    try:
        return status, json.loads(body)
    except ValueError:
        # Expected non-JSON failures (403 forbidden is plain text) are asserted by status alone.
        return status, {'text': body.decode('utf-8', 'replace')}


def _config(text: str) -> object:
    from agents.config_loader_runtime.io_runtime import parse_config_document_text

    return validate_project_config(
        parse_config_document_text(text, path=Path('ccb.config')),
        source_path=None,
        project_root=None,
    )


# --- panel request -------------------------------------------------------------------------


def test_residency_status_returns_only_the_contract() -> None:
    calls: list[tuple[str, str | None]] = []

    def action(operation: str, agent: str | None) -> dict[str, object]:
        calls.append((operation, agent))
        return {
            'status': 'ok',
            'reason': 'Some Free Text / with a path',
            'project_id': 'secret-id',
            'lease_path': '/private/socket',
            'agents': [
                {
                    'name': 'Coder', 'provider': 'pi', 'mode': 'auto', 'state': 'hibernated',
                    'reason': 'idle', 'pending': 'wake', 'last_action': 'sleep', 'last_result': 'ok',
                    'pid': 4242, 'checkpoint': '/home/user/.ccb/agents/coder/checkpoint',
                },
                {'name': 'reviewer', 'provider': 'claude', 'mode': 'ondemand', 'state': 'cold',
                 'pending': 'destroy', 'last_result': 'failed'},
                {'name': '../etc', 'provider': 'pi', 'mode': 'auto', 'state': 'resident'},
                {'name': 'broken', 'provider': 'pi', 'mode': 'yolo', 'state': 'resident'},
                'not-a-row',
            ],
        }

    assert sanitize_residency_payload(action('status', None)) == {
        'status': 'ok',
        'agents': [
            {'name': 'coder', 'provider': 'pi', 'mode': 'auto', 'state': 'hibernated', 'reason': 'idle',
             'pending': 'wake', 'last_action': 'sleep', 'last_result': 'ok'},
            {'name': 'reviewer', 'provider': 'claude', 'mode': 'ondemand', 'state': 'cold'},
        ],
    }
    assert calls == [('status', None)]


@pytest.mark.parametrize('state', ['awaiting_user', 'wake_timeout', 'wake_failed', 'wake_blocked'])
def test_residency_status_preserves_current_wake_outcome(state: str) -> None:
    row = {'name': 'coder', 'provider': 'codex', 'mode': 'auto', 'state': state}
    outcome = sanitize_residency_payload({'status': 'ok', 'agents': [{**row, 'action': 'wake'}]})
    assert outcome['agents'] == [{**row, 'action': 'wake'} if state == 'wake_failed' else row]


@pytest.mark.parametrize(
    ('payload', 'expected'),
    [
        ({'action': 'status'}, ('status', None)),
        ({'action': 'sleep', 'agent': 'Coder'}, ('sleep', 'coder')),
        ({'action': 'wake', 'agent': 'reviewer'}, ('wake', 'reviewer')),
    ],
)
def test_residency_request_parameters_accept_the_fixed_project_shape(
    payload: dict[str, object], expected: tuple[str, str | None],
) -> None:
    assert residency_request_parameters(payload) == expected


@pytest.mark.parametrize(
    'payload',
    [
        {},
        {'action': 'restart'},
        {'action': 'status', 'agent': 'coder'},
        {'action': 'status', 'project': 'p1'},
        {'action': 'wake', 'agent': 'coder', 'project_root': '/other'},
        {'action': 'wake', 'agent': 'coder', 'path': '/other/.ccb'},
        {'action': 'wake'},
        {'action': 'wake', 'agent': 'all'},
        {'action': 'wake', 'agent': '../coder'},
        {'action': 'wake', 'agent': 'coder/../../x'},
        {'action': 'wake', 'agent': ''},
        {'action': 'wake', 'agent': 7},
        {'action': 'wake', 'agent': 'a' * 40},
        {'action': 1},
    ],
)
def test_residency_request_parameters_reject_anything_else(payload: dict[str, object]) -> None:
    with pytest.raises(ValueError, match='invalid_request'):
        residency_request_parameters(payload)


def test_residency_request_never_starts_the_daemon_and_maps_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    requests: list[tuple[str, dict[str, object]]] = []
    answer: object = {'status': 'ok', 'agents': []}

    class Client:
        def with_timeout(self, timeout_s: float) -> 'Client':
            assert 0 < timeout_s <= 30
            return self

        def request(self, op: str, payload: dict | None) -> dict:
            requests.append((op, dict(payload or {})))
            if isinstance(answer, Exception):
                raise answer
            return dict(answer)  # type: ignore[arg-type]

    def unmounted(context):
        raise daemon_module.CcbdServiceError('project ccbd is unmounted; run `ccb` first')

    def never_start(*_args, **_kwargs):
        raise AssertionError('the panel must not start a daemon')

    monkeypatch.setattr(daemon_module, 'ensure_daemon_started', never_start)
    monkeypatch.setattr(daemon_module, 'connect_current_mounted_daemon', unmounted)
    with pytest.raises(ResidencyDaemonUnavailable) as offline:
        request_project_residency(object(), 'status', None)
    assert offline.value.code == 'daemon_offline'
    assert requests == []

    monkeypatch.setattr(
        daemon_module,
        'connect_current_mounted_daemon',
        lambda context: SimpleNamespace(client=Client(), started=False),
    )
    context = SimpleNamespace(project=SimpleNamespace(project_root=tmp_path))

    assert request_project_residency(context, 'status', None) == {'status': 'ok', 'agents': []}
    assert request_project_residency(context, 'wake', 'coder') == {'status': 'ok', 'agents': []}
    assert requests == [
        ('project_residency', {'action': 'status'}),
        ('project_residency', {'action': 'wake', 'agent': 'coder'}),
    ]

    answer = CcbdClientError('unknown op: project_residency')
    with pytest.raises(ResidencyDaemonUnavailable) as old:
        request_project_residency(context, 'status', None)
    assert old.value.code == 'daemon_unsupported'

    answer = CcbdClientError('timed out')
    with pytest.raises(ResidencyDaemonUnavailable) as slow:
        request_project_residency(context, 'sleep', 'coder')
    assert slow.value.code == 'daemon_timeout'

    answer = CcbdClientError('/private/path/socket: Connection refused')
    with pytest.raises(ResidencyDaemonUnavailable) as refused:
        request_project_residency(context, 'status', None)
    assert refused.value.code == 'daemon_unreachable'
    assert 'private' not in str(refused.value)


def test_residency_route_requires_the_token_and_passes_only_safe_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root, paths = _project(tmp_path, _EXISTING_CONFIG)
    seen: list[tuple[str, str | None]] = []

    def action(operation: str, agent: str | None) -> dict[str, object]:
        seen.append((operation, agent))
        return {'status': 'accepted', 'reason': 'Residency accepted!', 'agents': [
            {'name': agent or 'coder', 'provider': 'pi', 'mode': 'auto', 'state': 'resident', 'lease': '/x'},
        ]}

    with _server(tmp_path, _context(project_root, paths), residency_action=action) as handle:
        assert _call(handle, '/api/residency', method='POST', payload={'action': 'status'},
                     token=None)[0] == 403
        assert _call(handle, '/api/residency', method='POST', payload={'action': 'status'},
                     token='wrong')[0] == 403
        assert seen == []

        for payload in (
            {'action': 'status', 'project_root': str(project_root)},
            {'action': 'sleep', 'agent': 'coder', 'project': 'current'},
            {'action': 'sleep'},
            {'action': 'sleep', 'agent': 'all'},
        ):
            status, body = _call(handle, '/api/residency', method='POST', payload=payload)
            assert (status, body) == (400, {'status': 'error', 'error': 'invalid_request'})
        assert seen == []

        status, body = _call(handle, '/api/residency', method='POST', payload={'action': 'sleep', 'agent': 'Coder'})
        assert status == 200
        assert body == {
            'status': 'accepted',
            'agents': [{'name': 'coder', 'provider': 'pi', 'mode': 'auto', 'state': 'resident'}],
        }
        assert seen == [('sleep', 'coder')]


def test_residency_route_reports_offline_and_old_daemons_as_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root, paths = _project(tmp_path, _EXISTING_CONFIG)
    outcome: object = ResidencyDaemonUnavailable('daemon_offline')

    def action(_operation: str, _agent: str | None) -> dict[str, object]:
        if isinstance(outcome, Exception):
            raise outcome
        return dict(outcome)  # type: ignore[arg-type]

    with _server(tmp_path, _context(project_root, paths), residency_action=action) as handle:
        for code in ('daemon_offline', 'daemon_unsupported', 'daemon_unreachable'):
            outcome = ResidencyDaemonUnavailable(code)
            assert _call(handle, '/api/residency', method='POST', payload={'action': 'status'}) == (
                200, {'status': 'blocked', 'reason': code, 'agents': []},
            )
        outcome = {'status': 'ok', 'agents': [{'name': 'coder', 'checkpoint': '/private'}]}
        assert _call(handle, '/api/residency', method='POST', payload={'action': 'status'}) == (
            200, {'status': 'blocked', 'reason': 'invalid_response', 'agents': []},
        )
        outcome = {'status': 'blocked', 'reason': 'unknown_agent', 'agents': []}
        assert _call(handle, '/api/residency', method='POST',
                     payload={'action': 'wake', 'agent': 'ghost'})[1]['reason'] == 'unknown_agent'


# --- editor --------------------------------------------------------------------------------


def test_missing_config_drafts_the_built_in_default_without_pinning_the_demo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root, paths = _project(tmp_path, None)
    monkeypatch.setattr(
        config_ui_module, 'render_default_project_config_text', lambda: 'version = 2\n\n[windows]\nmain = "demo:omp"\n',
    )

    with _server(tmp_path, _context(project_root, paths)) as handle:
        status, config = _call(handle, '/api/config')
    assert status == 200
    assert config['exists'] is False
    assert config['digest'] is None
    # The draft is the built-in default as written: no table and no pin, so the implicit default applies
    # and a retained ordinary session of the demo is kept instead of being migrated.
    assert '[residency]' not in config['text'] and 'CCB_RESIDENCY' not in config['text']
    document = config['editor']['document']
    assert 'residency' not in document
    assert config['editor']['residency']['project'] is None
    demo = config['editor']['residency']['agents']
    assert [(row['name'], row['mode'], row['source'], row['reason']) for row in demo] == [
        ('demo', 'auto', 'inherited', ''),
    ]
    assert not (project_root / '.ccb' / 'ccb.config').exists()


def test_missing_config_save_keeps_a_retained_demo_session_ordinary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root, paths = _project(tmp_path, None)
    monkeypatch.setattr(
        config_ui_module, 'render_default_project_config_text', lambda: 'version = 2\n\n[windows]\nmain = "demo:omp"\n',
    )
    paths.agent_runtime_path('demo').parent.mkdir(parents=True, exist_ok=True)
    paths.agent_runtime_path('demo').write_text(json.dumps({'managed_by': 'tmux'}), encoding='utf-8')
    config_path = project_root / '.ccb' / 'ccb.config'

    with _server(tmp_path, _context(project_root, paths)) as handle:
        _, config = _call(handle, '/api/config')
        # Auto uses ordinary OMP residency while keeping the retained launch route.
        assert config['editor']['residency']['agents'] == [
            {'name': 'demo', 'provider': 'omp', 'mode': 'auto', 'source': 'inherited', 'reason': 'interactive_auto'},
        ]
        # Saving the draft as written migrates nothing and writes no table.
        status, body = _apply(handle, config['text'], config['digest'], 'save')
        assert status == 200 and body['residency_changed_agents'] == [], body
        assert '[residency]' not in config_path.read_text(encoding='utf-8')
        # The panel can pin Auto while preserving the ordinary native route.
        _, config = _call(handle, '/api/config')
        status, body = _apply(handle, config['text'] + '\n[residency]\ndefault_mode = "auto"\n', config['digest'], 'save')
        assert status == 200 and body['residency_changed_agents'] == [], body
        assert 'default_mode = "auto"' in config_path.read_text(encoding='utf-8')


def test_existing_config_is_served_verbatim_without_residency(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root, paths = _project(tmp_path, _EXISTING_CONFIG)

    with _server(tmp_path, _context(project_root, paths)) as handle:
        status, config = _call(handle, '/api/config')
        status2, capabilities = _call(handle, '/api/capabilities')
    assert (status, status2) == (200, 200)
    assert config['text'] == _EXISTING_CONFIG
    # Nothing is written back: the absent table stays absent while the implicit auto default applies.
    assert 'residency' not in config['editor']['document']
    assert config['editor']['residency']['project'] is None
    assert config['editor']['residency']['agents'] == [
        {'name': 'coder', 'provider': 'pi', 'mode': 'auto', 'source': 'inherited', 'reason': ''},
    ]
    assert (project_root / '.ccb' / 'ccb.config').read_text(encoding='utf-8') == _EXISTING_CONFIG

    by_provider = {row['id']: row for row in capabilities['providers']}
    assert capabilities['residency_platform_supported'] is True
    assert by_provider['pi']['residency_worker'] is True
    assert by_provider['pi']['residency_reason'] == ''
    assert by_provider['gemini']['residency_worker'] is False
    assert by_provider['gemini']['residency_reason'] == policy.blocker('gemini')


def test_editor_carries_residency_and_explicit_env_verbatim_and_reports_effective_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    config_text = (
        'version = 2\nentry_window = "main"\n\n[windows]\nmain = "coder:pi, reviewer:claude, analyst:gemini"\n\n'
        '[residency]\ndefault_mode = "auto"\n\n[agents.reviewer.env]\nCCB_RESIDENCY = "ondemand"\n'
    )
    project_root, paths = _project(tmp_path, config_text)

    with _server(tmp_path, _context(project_root, paths)) as handle:
        _, config = _call(handle, '/api/config')
    document = config['editor']['document']
    assert document['residency'] == {'default_mode': 'auto'}
    assert document['agents']['reviewer']['env'] == {'CCB_RESIDENCY': 'ondemand'}
    # The inherited mode never becomes part of what a visual save writes.
    assert 'CCB_RESIDENCY' not in document['agents'].get('coder', {}).get('env', {})
    rows = {row['name']: row for row in config['editor']['residency']['agents']}
    assert (rows['coder']['mode'], rows['coder']['source'], rows['coder']['reason']) == ('auto', 'inherited', '')
    assert (rows['reviewer']['mode'], rows['reviewer']['source'], rows['reviewer']['reason']) == (
        'ondemand', 'explicit', '',
    )
    assert (rows['analyst']['mode'], rows['analyst']['source']) == ('always', 'default')
    assert rows['analyst']['reason'] == policy.blocker('gemini')


def test_editor_keeps_a_timing_only_table_implicit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_home(monkeypatch, tmp_path)
    config_text = _EXISTING_CONFIG + '\n[residency]\nidle_s = 5\n'
    project_root, paths = _project(tmp_path, config_text)

    with _server(tmp_path, _context(project_root, paths)) as handle:
        _, config = _call(handle, '/api/config')
        status, rendered = _call(
            handle, '/api/render', method='POST', payload={'document': config['editor']['document']},
        )
        status2, validated = _call(handle, '/api/validate', method='POST', payload={'text': rendered['text']})
    assert config['editor']['document']['residency'] == {'idle_s': 5}
    assert config['editor']['residency']['project'] == {
        'default_mode': 'auto', 'idle_s': 5, 'probe_interval_s': 30,
    }
    assert config['editor']['residency']['agents'] == [
        {'name': 'coder', 'provider': 'pi', 'mode': 'auto', 'source': 'inherited', 'reason': ''},
    ]
    # A visual save renders the table as written: the implicit mode never becomes an explicit default_mode,
    # and the inherited key alone does not make the agent restart-bound.
    assert (status, status2) == (200, 200), rendered
    assert '[residency]\nidle_s = 5\n' in rendered['text'] and 'default_mode' not in rendered['text']
    assert validated['restart_bound_agents'] == []
    assert (project_root / '.ccb' / 'ccb.config').read_text(encoding='utf-8') == config_text


def test_editor_and_visual_save_drop_the_retired_minimum_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    config_text = _EXISTING_CONFIG + '\n[residency]\ndefault_mode = "auto"\nmin_resident_s = 900\n'
    project_root, paths = _project(tmp_path, config_text)
    config_path = project_root / '.ccb' / 'ccb.config'

    with _server(tmp_path, _context(project_root, paths)) as handle:
        _, config = _call(handle, '/api/config')
        # The editor document drops the retired key even where the table is copied as written;
        # the effective record keeps only the pair that takes effect.
        assert config['editor']['document']['residency'] == {'default_mode': 'auto'}
        assert config['editor']['residency']['project'] == {
            'default_mode': 'auto', 'idle_s': 1800, 'probe_interval_s': 30,
        }
        # A stale draft that still carries the key cannot render it back into the saved text.
        stale = dict(config['editor']['document'])
        stale['residency'] = {'default_mode': 'auto', 'min_resident_s': 900}
        status, rendered = _call(handle, '/api/render', method='POST', payload={'document': stale})
        assert status == 200, rendered
        assert 'min_resident_s' not in rendered['text'] and 'default_mode = "auto"' in rendered['text']
        status, body = _apply(handle, rendered['text'], config['digest'], 'save')
        assert status == 200 and body['residency_changed_agents'] == [], body
        saved = config_path.read_text(encoding='utf-8')
        assert 'min_resident_s' not in saved and 'default_mode = "auto"' in saved


def test_a_legacy_only_threshold_table_stays_absent_and_implicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    config_text = _EXISTING_CONFIG + '\n[residency]\nmin_resident_s = 900\n'
    project_root, paths = _project(tmp_path, config_text)
    config_path = project_root / '.ccb' / 'ccb.config'

    with _server(tmp_path, _context(project_root, paths)) as handle:
        _, config = _call(handle, '/api/config')
        # The retired key alone is no table: the draft normalizes it to absence, the implicit
        # default applies, and the project section stays unwritten.
        assert 'residency' not in config['editor']['document']
        assert config['editor']['residency']['project'] is None
        assert config['editor']['residency']['agents'] == [
            {'name': 'coder', 'provider': 'pi', 'mode': 'auto', 'source': 'inherited', 'reason': ''},
        ]
        status, rendered = _call(
            handle, '/api/render', method='POST', payload={'document': config['editor']['document']},
        )
        assert status == 200 and '[residency]' not in rendered['text'], rendered
        status, body = _apply(handle, rendered['text'], config['digest'], 'save')
        assert status == 200 and body['residency_changed_agents'] == [], body
        assert '[residency]' not in config_path.read_text(encoding='utf-8')


def test_capabilities_report_residency_support_without_the_project() -> None:
    capabilities = config_ui_provider_capabilities(environ={}, project_root=None, cli_models={})

    providers = {row['id']: row for row in capabilities['providers']}
    assert all(isinstance(row['residency_worker'], bool) for row in providers.values())
    assert providers['omp']['residency_worker'] is True
    assert all(
        (row['residency_reason'] == '') is row['residency_worker']
        for name, row in providers.items() if name != 'omp'
    )
    assert isinstance(capabilities['residency_platform_supported'], bool)


# --- apply: switch guard and restart binding ------------------------------------------------


def _apply(handle, text: str, digest: object, mode: str) -> tuple[int, dict[str, object]]:
    return _call(handle, '/api/apply', method='POST', payload={'text': text, 'expected_digest': digest, 'mode': mode})


@pytest.mark.parametrize(
    ('evidence', 'reason'),
    [
        ('hibernation', 'hibernation_record'),
        ('guard', 'residency_guard'),
        ('sidecar', 'launch_sidecar'),
        ('symlink', 'evidence_symlink'),
    ],
)
def test_apply_refuses_a_residency_switch_over_retained_worker_session_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, evidence: str, reason: str,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root, paths = _project(tmp_path, _ALWAYS_CONFIG)
    agent_dir = paths.agent_dir('coder')
    agent_dir.mkdir(parents=True)
    if evidence == 'hibernation':
        (agent_dir / 'hibernation.json').write_text('{"binding": {}}', encoding='utf-8')
    elif evidence == 'guard':
        guard_dir = agent_dir / 'provider-state' / 'pi'
        guard_dir.mkdir(parents=True)
        (guard_dir / 'residency-guard.json').write_text('{}', encoding='utf-8')
    elif evidence == 'sidecar':
        (paths.ccb_dir / '.pi-coder-session').write_text(
            json.dumps({'agent_name': 'coder', 'ccb_worker_signature': 'abc'}), encoding='utf-8',
        )
    else:
        (tmp_path / 'elsewhere.json').write_text('{}', encoding='utf-8')
        os.symlink(tmp_path / 'elsewhere.json', agent_dir / 'hibernation.json')
    config_path = project_root / '.ccb' / 'ccb.config'
    # The same switch written as raw TOML instead of the project default.
    raw_toml_switch = _ALWAYS_CONFIG + '\n[agents.coder.env]\nCCB_RESIDENCY = "auto"\n'

    with _server(tmp_path, _context(project_root, paths)) as handle:
        _, config = _call(handle, '/api/config')
        for candidate in (_AUTO_CONFIG, raw_toml_switch):
            status, body = _apply(handle, candidate, config['digest'], 'save')
            assert status == 409, body
            assert body['status'] == 'blocked'
            assert body['error'] == 'residency_switch_unsafe'
            assert body['reasons'] == {'coder': reason}
            assert 'coder' in body['detail'] and str(project_root) not in body['detail']
            if reason not in {'evidence_symlink', 'evidence_unprovable'}:
                # The advice never claims a restart or a clean stop releases the session.
                assert 'configure a new agent' in body['detail']
                assert 'wake' not in body['detail']
        assert config_path.read_text(encoding='utf-8') == _ALWAYS_CONFIG
        assert not any(path.name.startswith('ccb.config.bak') for path in config_path.parent.iterdir())

        # Releasing the session makes the very same switch saveable and restart-bound.
        shutil.rmtree(agent_dir)
        sidecar = paths.ccb_dir / '.pi-coder-session'
        if sidecar.exists():
            sidecar.unlink()
        status, body = _apply(handle, _AUTO_CONFIG, config['digest'], 'save')
        assert status == 200, body
        assert body['status'] == 'saved'
        assert body['restart_required'] is True
        assert body['residency_changed_agents'] == ['coder']
        assert 'coder' in body['restart_intent']['affected_agents']
        assert config_path.read_text(encoding='utf-8') == _AUTO_CONFIG


def test_apply_without_a_readable_layout_cannot_prove_a_switch(tmp_path: Path) -> None:
    assert residency_switch_blockers(('coder',), path_layout=None) == ({}, 'evidence_unprovable')
    assert residency_switch_blockers((), path_layout=None) == ({}, None)


def test_apply_without_evidence_blocks_no_mode_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root, paths = _project(tmp_path, _AUTO_CONFIG)
    config_path = project_root / '.ccb' / 'ccb.config'
    agent_dir = paths.agent_dir('coder')
    agent_dir.mkdir(parents=True)
    # Evidence of another agent, and ordinary files of this one, do not count.
    (agent_dir / 'runtime.json').write_text('{}', encoding='utf-8')
    (paths.ccb_dir / '.pi-other-session').write_text(json.dumps({'agent_name': 'other'}), encoding='utf-8')

    with _server(tmp_path, _context(project_root, paths)) as handle:
        _, config = _call(handle, '/api/config')
        status, body = _apply(handle, _AUTO_CONFIG.replace('default_mode = "auto"', 'default_mode = "ondemand"'),
                              config['digest'], 'save')
    assert status == 200, body
    assert body['residency_changed_agents'] == ['coder']
    assert 'default_mode = "ondemand"' in config_path.read_text(encoding='utf-8')


def test_timing_change_under_a_worker_mode_is_restart_bound_for_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root, paths = _project(tmp_path, _AUTO_CONFIG)
    agent_dir = paths.agent_dir('coder')
    agent_dir.mkdir(parents=True)
    # Retained evidence only refuses a mode switch, never a threshold change.
    (agent_dir / 'hibernation.json').write_text('{}', encoding='utf-8')

    with _server(tmp_path, _context(project_root, paths)) as handle:
        _, config = _call(handle, '/api/config')
        status, body = _apply(handle, _AUTO_CONFIG.replace('[residency]\n', '[residency]\nidle_s = 60\n'),
                              config['digest'], 'save')
    assert status == 200, body
    assert body['status'] == 'saved'
    assert body['restart_required'] is True
    assert body['residency_changed_agents'] == ['coder']
    assert 'coder' in body['restart_intent']['affected_agents']
    assert 'idle_s = 60' in (project_root / '.ccb' / 'ccb.config').read_text(encoding='utf-8')
    assert (agent_dir / 'hibernation.json').read_text(encoding='utf-8') == '{}'


def test_dropping_the_retired_threshold_saves_without_residency_restart_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root, paths = _project(tmp_path, _AUTO_CONFIG + 'min_resident_s = 900\n')

    with _server(tmp_path, _context(project_root, paths)) as handle:
        _, config = _call(handle, '/api/config')
        status, body = _apply(handle, _AUTO_CONFIG, config['digest'], 'save')
    assert status == 200, body
    assert body['status'] == 'saved'
    assert body['restart_required'] is True
    assert body['residency_changed_agents'] == []
    assert body['restart_intent']['affected_agents'] == []
    saved = (project_root / '.ccb' / 'ccb.config').read_text(encoding='utf-8')
    assert 'min_resident_s' not in saved and 'default_mode = "auto"' in saved


def test_restart_changes_track_the_effective_mode_and_timing() -> None:
    implicit = _config(_EXISTING_CONFIG)
    explicit_auto = _config(
        _EXISTING_CONFIG
        + '\n[residency]\ndefault_mode = "auto"\nidle_s = 1800\nprobe_interval_s = 30\n'
    )
    explicit_always = _config(_ALWAYS_CONFIG)
    always_short_idle = _config(_EXISTING_CONFIG + '\n[residency]\ndefault_mode = "always"\nidle_s = 5\n')
    auto_slow_probe = _config(_EXISTING_CONFIG + '\n[residency]\ndefault_mode = "auto"\nprobe_interval_s = 45\n')
    timing_only_short_idle = _config(_EXISTING_CONFIG + '\n[residency]\nidle_s = 5\n')

    # An explicit table with the default values changes nothing effective.
    assert residency_restart_changes(implicit, explicit_auto) == ()
    assert residency_restart_changes(implicit, auto_slow_probe) == ('coder',)
    assert residency_restart_changes(implicit, explicit_always) == ('coder',)
    assert residency_restart_changes(explicit_always, implicit) == ('coder',)
    # Timing under the implicit worker default is restart-bound, as under an explicit one.
    assert residency_restart_changes(implicit, timing_only_short_idle) == ('coder',)
    # Timing under `always` touches no worker.
    assert residency_restart_changes(explicit_always, always_short_idle) == ()


def test_dropping_or_editing_the_retired_minimum_threshold_restarts_no_worker() -> None:
    legacy = _config(_EXISTING_CONFIG + '\n[residency]\ndefault_mode = "auto"\nmin_resident_s = 900\n')
    without = _config(_AUTO_CONFIG)
    implicit_legacy = _config(_EXISTING_CONFIG + '\n[residency]\nmin_resident_s = 900\n')
    # The effective timing is the (idle_s, probe_interval_s) pair only: the retired key is
    # accepted and discarded at load, so removing or editing it alone moves no worker.
    assert residency_restart_changes(legacy, without) == ()
    assert residency_restart_changes(without, legacy) == ()
    assert residency_restart_changes(implicit_legacy, _config(_EXISTING_CONFIG)) == ()
    assert residency_restart_changes(
        legacy,
        _config(_EXISTING_CONFIG + '\n[residency]\ndefault_mode = "auto"\nmin_resident_s = 60\n'),
    ) == ()


def _suspects(before: str, after: str) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    return residency_switch_suspects(_config(before), _config(after))


def test_suspects_cover_record_moves_new_workers_and_dropped_agents() -> None:
    env_change = _AUTO_CONFIG + '\n[agents.coder.env]\nFOO = "1"\n'
    two = _EXISTING_CONFIG.replace('coder:pi', 'coder:pi, helper:claude')
    two_always = two + '\n[residency]\ndefault_mode = "always"\n'
    two_auto = two + '\n[residency]\ndefault_mode = "auto"\n'
    assert _suspects(_AUTO_CONFIG, env_change) == (('coder',), (), (), ())
    # The implicit default and an explicit table of the same mode are one record: no switch either way.
    assert _suspects(_EXISTING_CONFIG, _AUTO_CONFIG) == ((), (), (), ())
    assert _suspects(_AUTO_CONFIG, _EXISTING_CONFIG) == ((), (), (), ())
    assert _suspects(_ALWAYS_CONFIG, _AUTO_CONFIG) == (('coder',), ('coder',), (), ())
    assert _suspects(_AUTO_CONFIG, _ALWAYS_CONFIG) == (('coder',), (), (), ())
    assert _suspects(two_auto, _AUTO_CONFIG) == ((), (), ('helper',), ())
    # Thresholds alone are not a record change.
    assert _suspects(_AUTO_CONFIG, _AUTO_CONFIG.replace('[residency]\n', '[residency]\nidle_s = 5\n')) == ((), (), (), ())
    # Ordinary edits and removals are guarded only where evidence proves a worker session.
    assert _suspects(_ALWAYS_CONFIG, _ALWAYS_CONFIG + '\n[agents.coder.env]\nFOO = "1"\n') == (
        (), (), (), (('coder', False),),
    )
    assert _suspects(two_always, _ALWAYS_CONFIG) == ((), (), (), (('helper', True),))
    # An unreadable current config leaves every candidate a suspect and the dropped agents unknown.
    assert residency_switch_suspects(None, _config(_AUTO_CONFIG)) == (('coder',), ('coder',), None, ())


def test_apply_refuses_a_record_change_of_the_same_mode_over_a_retained_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root, paths = _project(tmp_path, _AUTO_CONFIG)
    agent_dir = paths.agent_dir('coder')
    agent_dir.mkdir(parents=True)
    candidate = _AUTO_CONFIG + '\n[agents.coder.env]\nFOO = "1"\n'

    with _server(tmp_path, _context(project_root, paths)) as handle:
        _, config = _call(handle, '/api/config')
        # The same record change without a retained session is an ordinary save.
        status, body = _apply(handle, candidate, config['digest'], 'save')
        assert status == 200 and body['residency_changed_agents'] == [], body

        (agent_dir / 'hibernation.json').write_text('{}', encoding='utf-8')
        _, config = _call(handle, '/api/config')
        status, body = _apply(handle, candidate.replace('FOO = "1"', 'FOO = "2"'), config['digest'], 'save')
        assert status == 409 and body['reasons'] == {'coder': 'hibernation_record'}, body
        assert 'coder' in body['detail'] and 'configure a new agent' in body['detail']
    assert 'FOO = "1"' in (project_root / '.ccb' / 'ccb.config').read_text(encoding='utf-8')


def test_apply_refuses_dropping_an_agent_with_a_retained_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_home(monkeypatch, tmp_path)
    two = _EXISTING_CONFIG.replace('coder:pi', 'coder:pi, helper:claude')
    two_always = two + '\n[residency]\ndefault_mode = "always"\n'
    project_root, paths = _project(tmp_path, two_always)
    helper_dir = paths.agent_dir('helper')
    (helper_dir / 'provider-state' / 'claude').mkdir(parents=True)
    (helper_dir / 'provider-state' / 'claude' / 'residency-guard.json').write_text('{}', encoding='utf-8')

    with _server(tmp_path, _context(project_root, paths)) as handle:
        _, config = _call(handle, '/api/config')
        status, body = _apply(handle, _ALWAYS_CONFIG, config['digest'], 'save')
    assert status == 409 and body['reasons'] == {'helper': 'deleted_residency_guard'}, body
    assert 'helper' in body['detail']
    assert (project_root / '.ccb' / 'ccb.config').read_text(encoding='utf-8') == two_always


@pytest.mark.parametrize(
    ('runtime', 'refused'),
    [({'managed_by': 'tmux'}, True), ({}, False), ({'managed_by': 'ccbd'}, True)],
)
def test_apply_hands_an_ordinary_session_to_a_worker_only_when_the_daemon_owns_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime: dict[str, object], refused: bool,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root, paths = _project(tmp_path, _ALWAYS_CONFIG)
    paths.agent_runtime_path('coder').parent.mkdir(parents=True, exist_ok=True)
    paths.agent_runtime_path('coder').write_text(json.dumps(runtime), encoding='utf-8')

    with _server(tmp_path, _context(project_root, paths)) as handle:
        _, config = _call(handle, '/api/config')
        status, body = _apply(handle, _AUTO_CONFIG, config['digest'], 'save')
    if refused:
        assert status == 409 and body['reasons'] == {'coder': 'ordinary_session'}, body
        assert (project_root / '.ccb' / 'ccb.config').read_text(encoding='utf-8') == _ALWAYS_CONFIG
    else:
        assert status == 200 and body['residency_changed_agents'] == ['coder'], body


def test_apply_keeps_an_existing_ordinary_session_when_the_implicit_default_becomes_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root, paths = _project(tmp_path, _EXISTING_CONFIG)
    paths.agent_runtime_path('coder').parent.mkdir(parents=True, exist_ok=True)
    paths.agent_runtime_path('coder').write_text(json.dumps({'managed_by': 'tmux'}), encoding='utf-8')
    raw_toml_switch = _EXISTING_CONFIG + '\n[agents.coder.env]\nCCB_RESIDENCY = "auto"\n'

    with _server(tmp_path, _context(project_root, paths)) as handle:
        _, config = _call(handle, '/api/config')
        # The implicit default keeps the agent ordinary for the sake of that session, and says so.
        assert config['editor']['residency']['project'] is None
        assert config['editor']['residency']['agents'] == [
            {'name': 'coder', 'provider': 'pi', 'mode': 'always', 'source': 'default', 'reason': 'existing_session'},
        ]
        # An explicit setting wins over that keep-alone; the guard still refuses the hand-over.
        for candidate in (_AUTO_CONFIG, raw_toml_switch):
            status, body = _apply(handle, candidate, config['digest'], 'save')
            assert status == 409 and body['reasons'] == {'coder': 'ordinary_session'}, body
    assert (project_root / '.ccb' / 'ccb.config').read_text(encoding='utf-8') == _EXISTING_CONFIG


def test_apply_with_an_unreadable_current_config_treats_every_new_worker_as_a_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    broken = 'this is not = valid toml\n'
    project_root, paths = _project(tmp_path, broken)
    paths.agent_dir('coder').mkdir(parents=True)
    (paths.agent_dir('coder') / 'hibernation.json').write_text('{}', encoding='utf-8')
    config_path = project_root / '.ccb' / 'ccb.config'
    digest = hashlib.sha256(config_path.read_bytes()).hexdigest()

    # The panel itself cannot serve invalid TOML, so the guard is driven directly: whichever way
    # the candidate moves the agent, the retained worker session refuses it.
    for candidate in (_AUTO_CONFIG, _EXISTING_CONFIG):
        status, body = config_ui_module._apply_candidate(
            {'text': candidate, 'expected_digest': digest, 'mode': 'save'},
            config_path=config_path,
            project_root=project_root,
            path_layout=paths,
            mutation_lock=threading.Lock(),
        )
        assert status == 409 and body['reasons'] == {'coder': 'hibernation_record'}, body
    assert config_path.read_text(encoding='utf-8') == broken


def test_apply_fails_closed_over_a_moved_ordinary_record_when_evidence_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root, paths = _project(
        tmp_path, 'version = 2\nentry_window = "main"\n\n[windows]\nmain = "coder:pi, reviewer:pi"\n',
    )
    config_path = project_root / '.ccb' / 'ccb.config'
    digest = hashlib.sha256(config_path.read_bytes()).hexdigest()
    # The reviewer record moves (an env entry), while the effective mode stays: an ordinary
    # record move. A symlink where the reviewer's session records are expected leaves the
    # evidence unreadable, so nothing may be assumed absent and the move is refused too.
    paths.agents_dir.mkdir(parents=True)
    elsewhere = tmp_path / 'reviewer-session-elsewhere'
    elsewhere.mkdir()
    os.symlink(elsewhere, paths.agent_dir('reviewer'))
    candidate = 'version = 2\nentry_window = "main"\n\n[windows]\nmain = "coder:pi, reviewer:pi"\n\n[agents.reviewer.env]\nFOO = "bar"\n'

    status, body = config_ui_module._apply_candidate(
        {'text': candidate, 'expected_digest': digest, 'mode': 'save'},
        config_path=config_path,
        project_root=project_root,
        path_layout=paths,
        mutation_lock=threading.Lock(),
    )

    assert status == 409, body
    assert body['status'] == 'blocked'
    assert body['error'] == 'residency_switch_unsafe'
    assert body['reasons'] == {'reviewer': 'evidence_symlink'}, body
    assert config_path.read_text(encoding='utf-8') == (
        'version = 2\nentry_window = "main"\n\n[windows]\nmain = "coder:pi, reviewer:pi"\n'
    )
