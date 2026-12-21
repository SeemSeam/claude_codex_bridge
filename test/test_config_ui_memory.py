from __future__ import annotations

from datetime import datetime
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

import pytest

from cli.models import ParsedConfigUiCommand
from cli.services.config_ui import prepare_config_ui
from project.identity_store import ensure_project_identity


def _context(project_root: Path):
    return SimpleNamespace(project=SimpleNamespace(project_root=project_root))


def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / 'isolated-home'
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('XDG_STATE_HOME', str(home / '.local' / 'state'))
    monkeypatch.setenv('XDG_CACHE_HOME', str(home / '.cache'))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(home / '.config'))
    return home


def _tree_snapshot(root: Path) -> dict[str, bytes | None]:
    snapshot: dict[str, bytes | None] = {}
    for entry in sorted(root.rglob('*')):
        rel = entry.relative_to(root).as_posix()
        if entry.is_symlink():
            snapshot[rel] = None
        elif entry.is_file():
            snapshot[rel] = entry.read_bytes()
        elif entry.is_dir():
            snapshot[rel + '/'] = None
    return snapshot


def _http_request(
    base_url: str,
    path: str,
    *,
    method: str = 'GET',
    payload: dict[str, object] | None = None,
    token: str | None = None,
    include_token: bool = True,
    raw_query_suffix: str = '',
) -> tuple[int, dict[str, str], bytes]:
    parsed = urlparse(base_url)
    effective_token = parse_qs(parsed.query)['token'][0] if token is None else token
    url = f'{parsed.scheme}://{parsed.netloc}{path}'
    query_parts: list[str] = []
    if include_token:
        query_parts.append(urlencode({'token': effective_token}))
    if raw_query_suffix:
        query_parts.append(raw_query_suffix)
    if query_parts:
        separator = '&' if '?' in url else '?'
        url = f'{url}{separator}{"&".join(query_parts)}'
    data = None if payload is None else json.dumps(payload).encode('utf-8')
    headers = {'Content-Type': 'application/json'} if data is not None else {}
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=3) as response:
            return response.status, dict(response.headers.items()), response.read()
    except HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def _json_request(
    base_url: str,
    path: str,
    *,
    method: str = 'GET',
    payload: dict[str, object] | None = None,
    token: str | None = None,
    include_token: bool = True,
    raw_query_suffix: str = '',
) -> tuple[int, dict[str, str], dict[str, object]]:
    status, headers, body = _http_request(
        base_url,
        path,
        method=method,
        payload=payload,
        token=token,
        include_token=include_token,
        raw_query_suffix=raw_query_suffix,
    )
    return status, headers, json.loads(body.decode('utf-8'))


def test_config_ui_memory_no_autoscan_and_bound_project_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    import resource_usage.memory as memory_module

    sampled = []
    original = memory_module.scan_memory

    def record_sample(project):
        sampled.append(project.project_root)
        return original(project)

    monkeypatch.setattr(memory_module, 'scan_memory', record_sample)

    project_a = tmp_path / 'project-bound-a'
    project_b = tmp_path / 'project-other-b'
    for project in (project_a, project_b):
        (project / '.ccb').mkdir(parents=True)
        ensure_project_identity(project)
        (project / '.ccb' / 'ccb.config').write_text('worker1:codex\n', encoding='utf-8')

    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>memory</title>', encoding='utf-8')

    before_a = _tree_snapshot(project_a)
    before_b = _tree_snapshot(project_b)

    handle = prepare_config_ui(
        _context(project_a),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='bound-memory-token',
        idle_timeout_s=3.0,
        reload_action=lambda _dry_run: {'status': 'unused'},
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()

    try:
        # Loading the project must not initiate a sample.
        for route in ('/', '/api/session', '/api/capabilities', '/api/config', '/api/theme'):
            status, _, _ = _http_request(handle.url, route)
            assert status == 200
        assert not sampled

        # Only the explicitly selected project is trusted.
        status, headers, body_bytes = _http_request(handle.url, '/api/resources/memory')
        assert status == 200
        assert sampled == [project_a.resolve()]
        assert headers.get('Cache-Control') == 'no-store'
        assert headers.get('X-Content-Type-Options') == 'nosniff'
        assert headers.get('Referrer-Policy') == 'no-referrer'

        raw_body = body_bytes.decode('utf-8')
        report = json.loads(raw_body)
        assert report['schema_version'] == 1
        assert report['report'] == 'resources'
        assert report['scope'] == 'project'
        assert report['platform'] in {'linux', 'macos', 'unsupported'}
        assert report['coverage'] in {'complete', 'partial', 'unsupported'}
        assert isinstance(report['observed_at'], str) and report['observed_at']
        datetime.fromisoformat(report['observed_at'])
        assert isinstance(report['errors_by_reason'], dict)
        assert isinstance(report['by_role'], dict)
        assert isinstance(report['by_agent'], dict)
        assert isinstance(report['by_provider'], dict)
        for metric_key in (
            'process_count',
            'pss_bytes',
            'swap_pss_bytes',
            'rss_bytes',
            'footprint_bytes',
        ):
            assert metric_key in report
            value = report[metric_key]
            assert value is None or (isinstance(value, int) and not isinstance(value, bool))

        # No paths, secrets, tokens, or PID fields leak in the JSON response
        for forbidden in (
            str(project_a),
            str(project_b),
            str(tmp_path),
            'bound-memory-token',
            'project-bound-a',
            'project-other-b',
            '"pid"',
            '"pids"',
        ):
            assert forbidden not in raw_body

        # Read-only guarantee: neither bound project nor sibling project was mutated
        assert _tree_snapshot(project_a) == before_a
        assert _tree_snapshot(project_b) == before_b

    finally:
        handle.close()
        thread.join(timeout=2)
    assert not thread.is_alive()


def test_config_ui_memory_untrusted_and_symlink_anchors_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)

    # 1. Missing project identity -> untrusted -> unknown (null) metrics, never 0
    untrusted_project = tmp_path / 'private-untrusted-project'
    (untrusted_project / '.ccb').mkdir(parents=True)
    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>untrusted</title>', encoding='utf-8')

    handle = prepare_config_ui(
        _context(untrusted_project),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='untrusted-token',
        idle_timeout_s=2.0,
        reload_action=lambda _dry_run: {'status': 'unused'},
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()
    try:
        status, _, raw_bytes = _http_request(handle.url, '/api/resources/memory')
        assert status == 200
        raw_text = raw_bytes.decode('utf-8')
        assert str(tmp_path) not in raw_text
        assert 'private-untrusted-project' not in raw_text
        report = json.loads(raw_text)
        assert report['coverage'] in {'partial', 'unsupported'}
        if report['coverage'] == 'partial':
            assert report['errors_by_reason'] == {'project_untrusted': 1}
        else:
            assert report['errors_by_reason'] == {'platform_unsupported': 1}
        assert report['process_count'] is None
        assert report['pss_bytes'] is None
        assert report['swap_pss_bytes'] is None
        assert report['rss_bytes'] is None
        assert report['footprint_bytes'] is None
    finally:
        handle.close()
        thread.join(timeout=2)
    assert not thread.is_alive()

    # 2. Symlinked .ccb anchor -> 422 sanitized allowlisted code, no path leak
    outside_target = tmp_path / 'outside-secret-target'
    outside_target.mkdir()
    symlink_project = tmp_path / 'symlink-anchor-project'
    symlink_project.mkdir()
    (symlink_project / '.ccb').symlink_to(outside_target, target_is_directory=True)

    handle_sym = prepare_config_ui(
        _context(symlink_project),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='symlink-token',
        idle_timeout_s=2.0,
        reload_action=lambda _dry_run: {'status': 'unused'},
    )
    thread_sym = threading.Thread(target=handle_sym.serve_forever, daemon=True)
    thread_sym.start()
    try:
        status, _, raw_bytes = _http_request(handle_sym.url, '/api/resources/memory')
        assert status == 422
        raw_text = raw_bytes.decode('utf-8')
        assert str(tmp_path) not in raw_text
        assert 'outside-secret-target' not in raw_text
        assert 'symlink-anchor-project' not in raw_text
        assert json.loads(raw_text) == {'status': 'error', 'error': 'project_anchor_symlink'}
    finally:
        handle_sym.close()
        thread_sym.join(timeout=2)
    assert not thread_sym.is_alive()


def test_config_ui_memory_auth_query_and_method_guards(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-memory-guard'
    (project_root / '.ccb').mkdir(parents=True)
    invocations: list[str] = []

    def _recording_memory() -> dict[str, object]:
        invocations.append('memory')
        return {'schema_version': 1, 'report': 'resources'}

    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>guard</title>', encoding='utf-8')
    handle = prepare_config_ui(
        _context(project_root),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='memory-secret-token',
        idle_timeout_s=2.0,
        reload_action=lambda _dry_run: {'status': 'unused'},
        memory_scan_action=_recording_memory,
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()

    try:
        # Missing, wrong, empty, duplicate, non-ASCII, and invalid percent-encoded tokens
        status, _, _ = _http_request(handle.url, '/api/resources/memory', include_token=False)
        assert status == 403
        status, _, _ = _http_request(handle.url, '/api/resources/memory', token='wrong-token')
        assert status == 403
        status, _, _ = _http_request(handle.url, '/api/resources/memory', token='')
        assert status == 403
        status, _, _ = _http_request(
            handle.url,
            '/api/resources/memory',
            raw_query_suffix='token=extra',
        )
        assert status == 403
        status, _, _ = _http_request(
            handle.url,
            '/api/resources/memory',
            raw_query_suffix='token=memory-secret-token',
        )
        assert status == 403
        status, _, _ = _http_request(handle.url, '/api/resources/memory', token='中文令牌')
        assert status == 403
        status, _, _ = _http_request(
            handle.url,
            '/api/resources/memory',
            include_token=False,
            raw_query_suffix='token=%FF',
        )
        assert status == 403

        # Reject any arbitrary project, path, PID, scope, agent, provider, source, or blank parameter
        for bad_path in (
            '/api/resources/memory?project=/etc',
            '/api/resources/memory?project=/tmp/other',
            '/api/resources/memory?path=/proc/1/smaps_rollup',
            '/api/resources/memory?pid=1',
            '/api/resources/memory?pids=1,2',
            '/api/resources/memory?scope=global',
            '/api/resources/memory?agent=worker1',
            '/api/resources/memory?provider=codex',
            '/api/resources/memory?source=linux',
            '/api/resources/memory?extra=',
        ):
            status, _, err = _json_request(handle.url, bad_path)
            assert status == 400
            assert err == {'status': 'error', 'error': 'unsupported query parameter'}

        # Unsupported HTTP methods
        status, _, _ = _http_request(handle.url, '/api/resources/memory', method='POST', payload={})
        assert status == 404
        for method in ('PUT', 'DELETE'):
            status, _, _ = _http_request(handle.url, '/api/resources/memory', method=method)
            assert status == 501

        assert invocations == []
    finally:
        handle.close()
        thread.join(timeout=2)
    assert not thread.is_alive()


def test_config_ui_memory_dedicated_lock_blocks_reentry_and_stays_independent(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / 'repo-memory-locks'
    (project_root / '.ccb').mkdir(parents=True)

    memory_entered = threading.Event()
    memory_release = threading.Event()
    allocated_entered = threading.Event()
    allocated_release = threading.Event()
    history_entered = threading.Event()
    history_release = threading.Event()
    reload_entered = threading.Event()
    reload_release = threading.Event()

    block_flags = {'memory': True, 'allocated': False, 'history': False, 'reload': False}
    fail_next_memory = {'fail': False}
    counts = {'memory': 0, 'allocated': 0, 'history': 0, 'reload': 0}

    def _memory_action() -> dict[str, object]:
        counts['memory'] += 1
        if fail_next_memory['fail']:
            fail_next_memory['fail'] = False
            raise OSError('transient sampling fault')
        if block_flags['memory']:
            memory_entered.set()
            assert memory_release.wait(timeout=3.0)
        return {'schema_version': 1, 'report': 'resources', 'scope': 'project'}

    def _allocated_action() -> dict[str, object]:
        counts['allocated'] += 1
        if block_flags['allocated']:
            allocated_entered.set()
            assert allocated_release.wait(timeout=3.0)
        return {'schema_version': 1, 'report': 'storage_allocated'}

    class _LockHistoryManager:
        def scan(self) -> dict[str, object]:
            counts['history'] += 1
            if block_flags['history']:
                history_entered.set()
                assert history_release.wait(timeout=3.0)
            return {'coverage': 'complete', 'generated_at': '2026-12-14T00:00:00Z', 'errors_by_reason': {}, 'agents': []}

        def preview(self, agent: str, retention_days: int) -> dict[str, object]:
            return {'preview_id': 'p1', 'agent': agent, 'retention_days': retention_days, 'candidates': [], 'has_more': False}

        def cleanup(self, _preview_id: str, ids: list[str]) -> dict[str, object]:
            return {'deleted_count': len(ids), 'deleted_bytes': 0, 'skipped_count': 0}

    def _reload_action(_dry_run: bool) -> dict[str, object]:
        counts['reload'] += 1
        if block_flags['reload']:
            reload_entered.set()
            assert reload_release.wait(timeout=3.0)
        return {'status': 'ok'}

    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>memory-locks</title>', encoding='utf-8')
    handle = prepare_config_ui(
        _context(project_root),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='memory-lock-token',
        idle_timeout_s=3.0,
        reload_action=_reload_action,
        history_manager=_LockHistoryManager(),
        allocated_scan_action=_allocated_action,
        memory_scan_action=_memory_action,
    )
    server_thread = threading.Thread(target=handle.serve_forever, daemon=True)
    server_thread.start()

    try:
        # 1. In-flight memory scan blocks re-entrant memory scan (409), NOT allocated/history/reload
        first_memory_result: list[tuple[int, dict[str, str], dict[str, object]]] = []
        t_mem = threading.Thread(
            target=lambda: first_memory_result.append(_json_request(handle.url, '/api/resources/memory'))
        )
        t_mem.start()
        assert memory_entered.wait(timeout=2.0)

        status_dup, _, body_dup = _json_request(handle.url, '/api/resources/memory')
        assert status_dup == 409
        assert body_dup == {'status': 'error', 'error': 'memory scan is already in progress'}
        assert counts['memory'] == 1

        status_alloc, _, _ = _json_request(handle.url, '/api/storage/allocated')
        assert status_alloc == 200
        status_hist, _, _ = _json_request(handle.url, '/api/storage/history')
        assert status_hist == 200
        status_reload, _, _ = _json_request(
            handle.url,
            '/api/reload',
            method='POST',
            payload={'dry_run': True, 'expected_digest': None},
        )
        assert status_reload == 200

        memory_release.set()
        t_mem.join(timeout=2.0)
        assert first_memory_result[0][0] == 200

        # 2. Reverse independence: blocked allocated, history, and reload do NOT block memory scan
        block_flags['memory'] = False

        block_flags['allocated'] = True
        alloc_result: list[tuple[int, dict[str, str], dict[str, object]]] = []
        t_alloc = threading.Thread(
            target=lambda: alloc_result.append(_json_request(handle.url, '/api/storage/allocated'))
        )
        t_alloc.start()
        assert allocated_entered.wait(timeout=2.0)
        status_mem_during_alloc, _, _ = _json_request(handle.url, '/api/resources/memory')
        assert status_mem_during_alloc == 200
        allocated_release.set()
        t_alloc.join(timeout=2.0)
        assert alloc_result[0][0] == 200
        block_flags['allocated'] = False

        block_flags['history'] = True
        hist_result: list[tuple[int, dict[str, str], dict[str, object]]] = []
        t_hist = threading.Thread(
            target=lambda: hist_result.append(_json_request(handle.url, '/api/storage/history'))
        )
        t_hist.start()
        assert history_entered.wait(timeout=2.0)
        status_mem_during_hist, _, _ = _json_request(handle.url, '/api/resources/memory')
        assert status_mem_during_hist == 200
        history_release.set()
        t_hist.join(timeout=2.0)
        assert hist_result[0][0] == 200
        block_flags['history'] = False

        block_flags['reload'] = True
        reload_result: list[tuple[int, dict[str, str], dict[str, object]]] = []
        t_reload = threading.Thread(
            target=lambda: reload_result.append(
                _json_request(
                    handle.url,
                    '/api/reload',
                    method='POST',
                    payload={'dry_run': True, 'expected_digest': None},
                )
            )
        )
        t_reload.start()
        assert reload_entered.wait(timeout=2.0)
        status_mem_during_reload, _, _ = _json_request(handle.url, '/api/resources/memory')
        assert status_mem_during_reload == 200
        reload_release.set()
        t_reload.join(timeout=2.0)
        assert reload_result[0][0] == 200
        block_flags['reload'] = False

        # 3. Lock is cleanly released after an exception so subsequent scans succeed
        fail_next_memory['fail'] = True
        status_err, _, err_body = _json_request(handle.url, '/api/resources/memory')
        assert status_err == 500
        assert err_body == {'status': 'error', 'error': 'memory scan failed'}

        status_recovered, _, _ = _json_request(handle.url, '/api/resources/memory')
        assert status_recovered == 200
    finally:
        memory_release.set()
        allocated_release.set()
        history_release.set()
        reload_release.set()
        handle.close()
        server_thread.join(timeout=2)
    assert not server_thread.is_alive()


def test_config_ui_memory_sanitizes_errors_and_never_leaks_sensitive_details(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / 'private-secret-project'
    (project_root / '.ccb').mkdir(parents=True)
    mode = {'kind': 'allowlisted_value'}

    def _failing_memory():
        kind = mode['kind']
        if kind == 'allowlisted_value':
            raise ValueError(f'project_anchor_symlink: leaked {project_root}/secret.db pid=4242')
        if kind == 'arbitrary_value':
            raise ValueError(f'cannot read /proc/4242/cmdline in {project_root} Bearer sk-secret-value')
        if kind == 'allowlisted_runtime_untrusted':
            raise RuntimeError(f'project_untrusted: {project_root}/.ccb/project.json pid=777')
        if kind == 'allowlisted_runtime_conflict':
            raise RuntimeError(f'project_identity_conflict: {project_root}/.ccb/project.json')
        if kind == 'arbitrary_runtime':
            raise RuntimeError('cmd=/usr/bin/codex --api-key=sk-secret-123 pid=888')
        if kind == 'permission_error':
            raise PermissionError(f'denied /proc/1234/smaps_rollup for {project_root} token=super-secret')
        if kind == 'os_error':
            raise OSError('sysctl failed pid=5555 /Users/alice/private')
        return ['not-a-dict']  # type: ignore[return-value]

    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>sanitize-memory</title>', encoding='utf-8')
    handle = prepare_config_ui(
        _context(project_root),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='sanitize-memory-token',
        idle_timeout_s=2.0,
        reload_action=lambda _dry_run: {'status': 'unused'},
        memory_scan_action=_failing_memory,
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()

    try:
        cases = (
            ('allowlisted_value', 422, 'project_anchor_symlink'),
            ('arbitrary_value', 422, 'invalid memory scope'),
            ('allowlisted_runtime_untrusted', 409, 'project_untrusted'),
            ('allowlisted_runtime_conflict', 409, 'project_identity_conflict'),
            ('arbitrary_runtime', 409, 'memory scan rejected'),
            ('permission_error', 500, 'memory scan failed'),
            ('os_error', 500, 'memory scan failed'),
            ('non_dict', 500, 'memory scan failed'),
        )
        for kind, expected_status, expected_error in cases:
            mode['kind'] = kind
            status, _, raw_bytes = _http_request(handle.url, '/api/resources/memory')
            raw_text = raw_bytes.decode('utf-8')
            assert status == expected_status
            assert json.loads(raw_text) == {'status': 'error', 'error': expected_error}
            for secret_marker in (
                str(project_root),
                'private-secret-project',
                '/proc/',
                'pid=',
                'sk-secret',
                'super-secret',
                'Bearer',
                'cmdline',
                '/Users/alice',
            ):
                assert secret_marker not in raw_text
    finally:
        handle.close()
        thread.join(timeout=2)
    assert not thread.is_alive()
