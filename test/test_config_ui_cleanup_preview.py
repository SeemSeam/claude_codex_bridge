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
from storage.paths import PathLayout


def _context(project_root: Path):
    return SimpleNamespace(project=SimpleNamespace(project_root=project_root))


def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / 'isolated-home'
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('XDG_STATE_HOME', str(home / '.local' / 'state'))
    monkeypatch.setenv('XDG_DATA_HOME', str(home / '.local' / 'share'))
    monkeypatch.setenv('XDG_CACHE_HOME', str(home / '.cache'))
    monkeypatch.setenv('XDG_CONFIG_HOME', str(home / '.config'))
    monkeypatch.delenv('CCB_RUNTIME_STATE_HOME', raising=False)
    monkeypatch.delenv('CCB_DATA_HOME', raising=False)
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


def test_config_ui_cleanup_preview_no_autoscan_bound_scope_and_no_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    import cli.services.cleanup as cleanup_module
    import resource_usage.cleanup_preview as cleanup_preview_module
    import resource_usage.discovery as discovery_module

    resolved_calls: list[tuple[Path, str | None]] = []
    previewed_roots: list[Path] = []
    original_resolve = discovery_module.resolve_project
    original_preview = cleanup_preview_module.preview_cleanup

    def _record_resolve(cwd: Path, project: str | None = None):
        resolved_calls.append((Path(cwd), project))
        return original_resolve(cwd, project)

    def _record_preview(project):
        previewed_roots.append(project.project_root)
        return original_preview(project)

    def _forbid_cleanup(*_args, **_kwargs):
        raise AssertionError('cleanup preview must never invoke real cleanup execution')

    class _ForbidHistoryManager:
        def scan(self):
            raise AssertionError('cleanup preview must never invoke history scan')

        def preview(self, *_args, **_kwargs):
            raise AssertionError('cleanup preview must never invoke history preview')

        def cleanup(self, *_args, **_kwargs):
            raise AssertionError('cleanup preview must never invoke history cleanup')

    monkeypatch.setattr(discovery_module, 'resolve_project', _record_resolve)
    monkeypatch.setattr(cleanup_preview_module, 'preview_cleanup', _record_preview)
    monkeypatch.setattr(cleanup_module, 'cleanup_project_storage', _forbid_cleanup)
    monkeypatch.setattr(
        cleanup_module,
        'cleanup_current_project_legacy_provider_caches',
        _forbid_cleanup,
    )
    monkeypatch.setattr(
        cleanup_module,
        'cleanup_orphaned_legacy_provider_caches',
        _forbid_cleanup,
    )

    project_a = tmp_path / 'project-bound-preview-a'
    project_b = tmp_path / 'project-sibling-preview-b'
    for project in (project_a, project_b):
        (project / '.ccb').mkdir(parents=True)
        ensure_project_identity(project)
        (project / '.ccb' / 'ccb.config').write_text('worker1:claude\n', encoding='utf-8')

    layout_a = PathLayout(project_a)
    cache_a = (
        layout_a.agent_provider_state_dir('worker1', 'claude')
        / 'home'
        / '.cache'
        / 'claude'
        / 'very-secret-cache-filename.bin'
    )
    cache_a.parent.mkdir(parents=True, exist_ok=True)
    cache_a.write_bytes(b'a' * 4096)

    layout_b = PathLayout(project_b)
    cache_b = (
        layout_b.agent_provider_state_dir('worker1', 'claude')
        / 'home'
        / '.cache'
        / 'claude'
        / 'sibling-only-cache.bin'
    )
    cache_b.parent.mkdir(parents=True, exist_ok=True)
    cache_b.write_bytes(b'b' * 65536)

    before_a = _tree_snapshot(project_a)
    before_b = _tree_snapshot(project_b)

    handle = prepare_config_ui(
        _context(project_a),
        ParsedConfigUiCommand(project=None),
        token='bound-preview-token',
        idle_timeout_s=3.0,
        reload_action=lambda _dry_run: {'status': 'unused'},
        history_manager=_ForbidHistoryManager(),
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()

    try:
        # Loading the UI and non-preview APIs must never trigger cleanup preview.
        for route in ('/', '/api/session', '/api/capabilities', '/api/config', '/api/theme'):
            status, _, body = _http_request(handle.url, route)
            assert status == 200
            if route == '/':
                body.decode('utf-8')
        assert not resolved_calls
        assert not previewed_roots

        status, headers, body_bytes = _http_request(handle.url, '/api/resources/cleanup-preview')
        assert status == 200
        assert headers.get('Cache-Control') == 'no-store'
        assert headers.get('X-Content-Type-Options') == 'nosniff'
        assert headers.get('Referrer-Policy') == 'no-referrer'
        assert resolved_calls == [(project_a.resolve(), str(project_a.resolve()))]
        assert previewed_roots == [project_a.resolve()]

        raw_body = body_bytes.decode('utf-8')
        report = json.loads(raw_body)
        assert set(report) == {
            'schema_version',
            'report',
            'scope',
            'observed_at',
            'coverage',
            'errors_by_reason',
            'blocked',
            'candidate_count',
            'logical_bytes',
            'estimated_reclaimable_bytes',
            'by_category',
            'skipped_by_reason',
        }
        assert report['schema_version'] == 1
        assert report['report'] == 'cleanup_preview'
        assert report['scope'] == 'project'
        assert report['coverage'] in {'complete', 'partial', 'unsupported'}
        assert isinstance(report['observed_at'], str) and report['observed_at']
        datetime.fromisoformat(report['observed_at'].replace('Z', '+00:00'))
        assert isinstance(report['blocked'], bool)
        assert isinstance(report['errors_by_reason'], dict)
        assert isinstance(report['skipped_by_reason'], dict)
        assert isinstance(report['by_category'], dict)

        if report['blocked']:
            assert report['estimated_reclaimable_bytes'] is None
            assert report['by_category'] == {}
        else:
            assert isinstance(report['candidate_count'], int) and report['candidate_count'] >= 1
            assert report['logical_bytes'] == 4096
            assert 'claude_tool_cache' in report['by_category']
            if report['coverage'] == 'unsupported':
                assert report['estimated_reclaimable_bytes'] is None
            else:
                assert (
                    isinstance(report['estimated_reclaimable_bytes'], int)
                    and not isinstance(report['estimated_reclaimable_bytes'], bool)
                    and report['estimated_reclaimable_bytes'] >= 0
                )

        for forbidden in (
            str(project_a),
            str(project_b),
            str(tmp_path),
            'bound-preview-token',
            'project-bound-preview-a',
            'project-sibling-preview-b',
            'very-secret-cache-filename',
            'sibling-only-cache',
            '"paths"',
            '"project_root"',
            '"pid"',
            '"preview_id"',
        ):
            assert forbidden not in raw_body

        # Read-only guarantee: neither bound project nor sibling project was mutated.
        assert _tree_snapshot(project_a) == before_a
        assert _tree_snapshot(project_b) == before_b
    finally:
        handle.close()
        thread.join(timeout=2)
    assert not thread.is_alive()


def test_config_ui_cleanup_preview_untrusted_and_symlink_anchors_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)

    # 1. Missing project identity -> blocked, no reclaim promised, no writes, no path leaks.
    untrusted_project = tmp_path / 'private-untrusted-preview'
    (untrusted_project / '.ccb').mkdir(parents=True)
    before_untrusted = _tree_snapshot(untrusted_project)

    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>untrusted-preview</title>', encoding='utf-8')

    handle = prepare_config_ui(
        _context(untrusted_project),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='untrusted-preview-token',
        idle_timeout_s=2.0,
        reload_action=lambda _dry_run: {'status': 'unused'},
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()
    try:
        status, _, raw_bytes = _http_request(handle.url, '/api/resources/cleanup-preview')
        assert status == 200
        raw_text = raw_bytes.decode('utf-8')
        assert str(tmp_path) not in raw_text
        assert 'private-untrusted-preview' not in raw_text
        report = json.loads(raw_text)
        assert report['blocked'] is True
        assert report['estimated_reclaimable_bytes'] is None
        assert report['by_category'] == {}
        assert report['errors_by_reason']
        assert _tree_snapshot(untrusted_project) == before_untrusted

        # A live panel must not follow a replaced project root into a sibling.
        sibling = tmp_path / 'private-sibling'
        (sibling / '.ccb').mkdir(parents=True)
        ensure_project_identity(sibling)
        untrusted_project.rename(tmp_path / 'original')
        untrusted_project.symlink_to(sibling, target_is_directory=True)
        status, _, payload = _json_request(handle.url, '/api/resources/cleanup-preview')
        assert status == 409 and payload == {'status': 'error', 'error': 'project_binding_mismatch'}
    finally:
        handle.close()
        thread.join(timeout=2)
    assert not thread.is_alive()

    # 2. Symlinked .ccb anchor -> 422 allowlisted code, no path or target name leaks.
    outside_target = tmp_path / 'outside-secret-preview-target'
    outside_target.mkdir()
    symlink_project = tmp_path / 'symlink-preview-project'
    symlink_project.mkdir()
    (symlink_project / '.ccb').symlink_to(outside_target, target_is_directory=True)

    handle_sym = prepare_config_ui(
        _context(symlink_project),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='symlink-preview-token',
        idle_timeout_s=2.0,
        reload_action=lambda _dry_run: {'status': 'unused'},
    )
    thread_sym = threading.Thread(target=handle_sym.serve_forever, daemon=True)
    thread_sym.start()
    try:
        status, _, raw_bytes = _http_request(handle_sym.url, '/api/resources/cleanup-preview')
        assert status == 422
        raw_text = raw_bytes.decode('utf-8')
        assert str(tmp_path) not in raw_text
        assert 'outside-secret-preview-target' not in raw_text
        assert 'symlink-preview-project' not in raw_text
        assert json.loads(raw_text) == {'status': 'error', 'error': 'project_anchor_symlink'}
    finally:
        handle_sym.close()
        thread_sym.join(timeout=2)
    assert not thread_sym.is_alive()


def test_config_ui_cleanup_preview_auth_query_and_method_guards(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-preview-guard'
    (project_root / '.ccb').mkdir(parents=True)
    invocations: list[str] = []

    def _recording_preview() -> dict[str, object]:
        invocations.append('cleanup_preview')
        return {
            'schema_version': 1,
            'report': 'cleanup_preview',
            'scope': 'project',
            'observed_at': '2026-12-14T00:00:00Z',
            'coverage': 'complete',
            'errors_by_reason': {},
            'blocked': False,
            'candidate_count': 0,
            'logical_bytes': 0,
            'estimated_reclaimable_bytes': 0,
            'by_category': {},
            'skipped_by_reason': {},
        }

    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>guard-preview</title>', encoding='utf-8')
    handle = prepare_config_ui(
        _context(project_root),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='preview-secret-token',
        idle_timeout_s=2.0,
        reload_action=lambda _dry_run: {'status': 'unused'},
        cleanup_preview_action=_recording_preview,
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()

    try:
        # Missing, wrong, empty, duplicate, non-ASCII, and invalid percent-encoded tokens.
        status, _, _ = _http_request(
            handle.url, '/api/resources/cleanup-preview', include_token=False
        )
        assert status == 403
        status, _, _ = _http_request(
            handle.url, '/api/resources/cleanup-preview', token='wrong-token'
        )
        assert status == 403
        status, _, _ = _http_request(handle.url, '/api/resources/cleanup-preview', token='')
        assert status == 403
        status, _, _ = _http_request(
            handle.url,
            '/api/resources/cleanup-preview',
            raw_query_suffix='token=extra',
        )
        assert status == 403
        status, _, _ = _http_request(
            handle.url,
            '/api/resources/cleanup-preview',
            raw_query_suffix='token=preview-secret-token',
        )
        assert status == 403
        status, _, _ = _http_request(
            handle.url, '/api/resources/cleanup-preview', token='中文令牌'
        )
        assert status == 403
        status, _, _ = _http_request(
            handle.url,
            '/api/resources/cleanup-preview',
            include_token=False,
            raw_query_suffix='token=%FF',
        )
        assert status == 403

        # Reject any extra query parameter (project, multi-project, global, execute, legacy, etc.).
        for bad_path in (
            '/api/resources/cleanup-preview?project=/etc',
            '/api/resources/cleanup-preview?project=/tmp/other',
            '/api/resources/cleanup-preview?projects=/tmp/a,/tmp/b',
            '/api/resources/cleanup-preview?path=/tmp/foo',
            '/api/resources/cleanup-preview?scope=projects',
            '/api/resources/cleanup-preview?scope=global',
            '/api/resources/cleanup-preview?global=1',
            '/api/resources/cleanup-preview?legacy_provider_caches=1',
            '/api/resources/cleanup-preview?execute=true',
            '/api/resources/cleanup-preview?confirm=1',
            '/api/resources/cleanup-preview?agent=worker1',
            '/api/resources/cleanup-preview?extra=',
        ):
            status, _, err = _json_request(handle.url, bad_path)
            assert status == 400
            assert err == {'status': 'error', 'error': 'unsupported query parameter'}

        # No execution endpoint or write methods exist for cache cleanup.
        status, _, _ = _http_request(
            handle.url, '/api/resources/cleanup-preview', method='POST', payload={}
        )
        assert status == 404
        status, _, _ = _http_request(
            handle.url, '/api/resources/cleanup', method='POST', payload={}
        )
        assert status == 404
        status, _, _ = _http_request(handle.url, '/api/resources/cleanup', method='GET')
        assert status == 404
        for method in ('PUT', 'DELETE'):
            status, _, _ = _http_request(
                handle.url, '/api/resources/cleanup-preview', method=method
            )
            assert status == 501

        assert invocations == []
    finally:
        handle.close()
        thread.join(timeout=2)
    assert not thread.is_alive()


def test_config_ui_cleanup_preview_dedicated_lock_blocks_reentry_and_stays_independent(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / 'repo-preview-locks'
    (project_root / '.ccb').mkdir(parents=True)

    preview_entered = threading.Event()
    preview_release = threading.Event()
    memory_entered = threading.Event()
    memory_release = threading.Event()
    allocated_entered = threading.Event()
    allocated_release = threading.Event()
    history_entered = threading.Event()
    history_release = threading.Event()
    reload_entered = threading.Event()
    reload_release = threading.Event()

    block_flags = {
        'cleanup_preview': True,
        'memory': False,
        'allocated': False,
        'history': False,
        'reload': False,
    }
    fail_next_preview = {'fail': False}
    counts = {'cleanup_preview': 0, 'memory': 0, 'allocated': 0, 'history': 0, 'reload': 0}

    def _cleanup_preview_action() -> dict[str, object]:
        counts['cleanup_preview'] += 1
        if fail_next_preview['fail']:
            fail_next_preview['fail'] = False
            raise OSError('transient preview I/O fault')
        if block_flags['cleanup_preview']:
            preview_entered.set()
            assert preview_release.wait(timeout=3.0)
        return {
            'schema_version': 1,
            'report': 'cleanup_preview',
            'scope': 'project',
            'observed_at': '2026-12-14T00:00:00Z',
            'coverage': 'complete',
            'errors_by_reason': {},
            'blocked': False,
            'candidate_count': 0,
            'logical_bytes': 0,
            'estimated_reclaimable_bytes': 0,
            'by_category': {},
            'skipped_by_reason': {},
        }

    def _memory_action() -> dict[str, object]:
        counts['memory'] += 1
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
            return {
                'coverage': 'complete',
                'generated_at': '2026-12-14T00:00:00Z',
                'errors_by_reason': {},
                'agents': [],
            }

        def preview(self, agent: str, retention_days: int) -> dict[str, object]:
            return {
                'preview_id': 'p1',
                'agent': agent,
                'retention_days': retention_days,
                'candidates': [],
                'has_more': False,
            }

        def cleanup(self, _preview_id: str, ids: list[str]) -> dict[str, object]:
            return {'deleted_count': len(ids), 'deleted_bytes': 0, 'skipped_count': 0}

    def _reload_action(_dry_run: bool) -> dict[str, object]:
        counts['reload'] += 1
        if block_flags['reload']:
            reload_entered.set()
            assert reload_release.wait(timeout=3.0)
        return {'status': 'ok'}

    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>preview-locks</title>', encoding='utf-8')
    handle = prepare_config_ui(
        _context(project_root),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='preview-lock-token',
        idle_timeout_s=3.0,
        reload_action=_reload_action,
        history_manager=_LockHistoryManager(),
        allocated_scan_action=_allocated_action,
        memory_scan_action=_memory_action,
        cleanup_preview_action=_cleanup_preview_action,
    )
    server_thread = threading.Thread(target=handle.serve_forever, daemon=True)
    server_thread.start()

    try:
        # 1. In-flight cleanup preview blocks re-entrant preview (409), NOT other operations.
        first_preview_result: list[tuple[int, dict[str, str], dict[str, object]]] = []
        t_prev = threading.Thread(
            target=lambda: first_preview_result.append(
                _json_request(handle.url, '/api/resources/cleanup-preview')
            )
        )
        t_prev.start()
        assert preview_entered.wait(timeout=2.0)

        status_dup, _, body_dup = _json_request(handle.url, '/api/resources/cleanup-preview')
        assert status_dup == 409
        assert body_dup == {
            'status': 'error',
            'error': 'cleanup preview is already in progress',
        }
        assert counts['cleanup_preview'] == 1

        status_mem, _, _ = _json_request(handle.url, '/api/resources/memory')
        assert status_mem == 200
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

        preview_release.set()
        t_prev.join(timeout=2.0)
        assert first_preview_result[0][0] == 200

        # 2. Reverse independence: blocked memory, allocated, history, and reload do NOT block preview.
        block_flags['cleanup_preview'] = False

        block_flags['memory'] = True
        mem_result: list[tuple[int, dict[str, str], dict[str, object]]] = []
        t_mem = threading.Thread(
            target=lambda: mem_result.append(_json_request(handle.url, '/api/resources/memory'))
        )
        t_mem.start()
        assert memory_entered.wait(timeout=2.0)
        status_during_mem, _, _ = _json_request(handle.url, '/api/resources/cleanup-preview')
        assert status_during_mem == 200
        memory_release.set()
        t_mem.join(timeout=2.0)
        assert mem_result[0][0] == 200
        block_flags['memory'] = False

        block_flags['allocated'] = True
        alloc_result: list[tuple[int, dict[str, str], dict[str, object]]] = []
        t_alloc = threading.Thread(
            target=lambda: alloc_result.append(
                _json_request(handle.url, '/api/storage/allocated')
            )
        )
        t_alloc.start()
        assert allocated_entered.wait(timeout=2.0)
        status_during_alloc, _, _ = _json_request(handle.url, '/api/resources/cleanup-preview')
        assert status_during_alloc == 200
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
        status_during_hist, _, _ = _json_request(handle.url, '/api/resources/cleanup-preview')
        assert status_during_hist == 200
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
        status_during_reload, _, _ = _json_request(handle.url, '/api/resources/cleanup-preview')
        assert status_during_reload == 200
        reload_release.set()
        t_reload.join(timeout=2.0)
        assert reload_result[0][0] == 200
        block_flags['reload'] = False

        # 3. Lock is cleanly released after an exception so subsequent previews succeed.
        fail_next_preview['fail'] = True
        status_err, _, err_body = _json_request(handle.url, '/api/resources/cleanup-preview')
        assert status_err == 500
        assert err_body == {'status': 'error', 'error': 'cleanup preview failed'}

        status_recovered, _, _ = _json_request(handle.url, '/api/resources/cleanup-preview')
        assert status_recovered == 200
    finally:
        preview_release.set()
        memory_release.set()
        allocated_release.set()
        history_release.set()
        reload_release.set()
        handle.close()
        server_thread.join(timeout=2)
    assert not server_thread.is_alive()


def test_config_ui_cleanup_preview_sanitizes_payload_blocked_reclaim_and_errors(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / 'private-secret-preview'
    (project_root / '.ccb').mkdir(parents=True)
    mode = {'kind': 'blocked_leaky_payload'}

    def _preview_stub():
        kind = mode['kind']
        if kind == 'blocked_leaky_payload':
            return {
                'schema_version': 99,
                'report': 'other_report',
                'scope': 'global',
                'observed_at': f'leaked:{project_root}/secret.log',
                'coverage': 'complete',
                'blocked': True,
                'candidate_count': 3,
                'logical_bytes': 8192,
                'estimated_reclaimable_bytes': 8192,
                'errors_by_reason': {
                    'daemon_running': 1,
                    f'leaked/{project_root}/ccbd.sock': 2,
                    'private_filename': 1,
                },
                'skipped_by_reason': {
                    'versions_dir_is_symlink': 1,
                    'C:\\Users\\alice\\secret': 1,
                },
                'by_category': {
                    'claude_tool_cache': {
                        'candidate_count': 1,
                        'logical_bytes': 4096,
                        'estimated_reclaimable_bytes': 4096,
                        'paths': [str(project_root / '.ccb' / 'secret')],
                    },
                    'private_filename': {'candidate_count': 0, 'logical_bytes': 0},
                    f'{project_root}/private.bin': {
                        'candidate_count': 2,
                        'logical_bytes': 4096,
                        'estimated_reclaimable_bytes': 4096,
                    },
                },
                'project_root': str(project_root),
                'paths': [str(project_root / 'secret.db')],
                'preview_id': 'never-an-execution-token',
                'pid': 4242,
            }
        if kind in ('valid_unblocked_payload', 'partial_payload'):
            return {
                'schema_version': 1,
                'report': 'cleanup_preview',
                'scope': 'project',
                'observed_at': '2026-12-14T12:34:56Z',
                'coverage': 'partial' if kind == 'partial_payload' else 'complete',
                'blocked': False,
                'candidate_count': 2,
                'logical_bytes': 6144,
                'estimated_reclaimable_bytes': 4096,
                'errors_by_reason': {},
                'skipped_by_reason': {'versions_dir_is_symlink': 1},
                'by_category': {
                    'claude_tool_cache': {
                        'candidate_count': 1,
                        'logical_bytes': 4096,
                        'estimated_reclaimable_bytes': 4096,
                        'files': ['/home/alice/secret-cache'],
                    },
                    'pane_crash_log': {
                        'candidate_count': 1,
                        'logical_bytes': 2048,
                        'estimated_reclaimable_bytes': 0,
                    },
                },
                'project_root': str(project_root),
            }
        if kind == 'malformed_blocked_flag':
            return {
                'schema_version': 1,
                'report': 'cleanup_preview',
                'scope': 'project',
                'observed_at': '2026-12-14T12:34:56Z',
                'coverage': 'complete',
                'blocked': 'false',
                'candidate_count': 1,
                'logical_bytes': 1024,
                'estimated_reclaimable_bytes': 1024,
                'errors_by_reason': {},
                'by_category': {},
                'skipped_by_reason': {},
            }
        if kind == 'allowlisted_value':
            raise ValueError(f'project_anchor_symlink: leaked {project_root}/secret.db pid=4242')
        if kind == 'arbitrary_value':
            raise ValueError(f'cannot resolve {project_root}/auth.db Bearer sk-secret-value')
        if kind == 'allowlisted_runtime_socket':
            raise RuntimeError(f'daemon_socket_present: {project_root}/.ccb/ccbd/ccbd.sock')
        if kind == 'allowlisted_runtime_delivery':
            raise RuntimeError(f'pending_delivery: {project_root}/.ccb/mailbox/msg-1')
        if kind == 'allowlisted_runtime_ledger':
            raise RuntimeError(f'ledger_corrupt: {project_root}/.ccb/jobs.jsonl')
        if kind == 'arbitrary_runtime':
            raise RuntimeError('cmd=/usr/bin/claude --api-key=sk-secret-123 pid=888')
        if kind == 'permission_error':
            raise PermissionError(f'denied {project_root}/.ccb/auth.db token=super-secret')
        if kind == 'os_error':
            raise OSError('lstat failed /Users/alice/private pid=5555')
        return ['not-a-dict']  # type: ignore[return-value]

    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>sanitize-preview</title>', encoding='utf-8')
    handle = prepare_config_ui(
        _context(project_root),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='sanitize-preview-token',
        idle_timeout_s=2.0,
        reload_action=lambda _dry_run: {'status': 'unused'},
        cleanup_preview_action=_preview_stub,
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()

    secret_markers = (
        'private_filename',
        str(project_root),
        'private-secret-preview',
        'secret.log',
        'secret.db',
        'ccbd.sock',
        'private.bin',
        'secret-cache',
        'never-an-execution-token',
        'sk-secret',
        'super-secret',
        'Bearer',
        'pid=',
        '/Users/alice',
        'C:\\Users\\alice',
        '/home/alice',
    )

    try:
        # 1. Blocked payload strips paths/extras and never promises reclaimable bytes.
        status, _, raw_bytes = _http_request(handle.url, '/api/resources/cleanup-preview')
        assert status == 200
        raw_text = raw_bytes.decode('utf-8')
        for marker in secret_markers:
            assert marker not in raw_text
        assert json.loads(raw_text) == {
            'schema_version': 1,
            'report': 'cleanup_preview',
            'scope': 'project',
            'observed_at': None,
            'coverage': 'complete',
            'errors_by_reason': {'daemon_running': 1, 'unknown_reason': 3},
            'blocked': True,
            'candidate_count': 3,
            'logical_bytes': 8192,
            'estimated_reclaimable_bytes': None,
            'by_category': {
                'claude_tool_cache': {
                    'candidate_count': 1,
                    'logical_bytes': 4096,
                    'estimated_reclaimable_bytes': None,
                },
                'other': {
                    'candidate_count': 2,
                    'logical_bytes': 4096,
                    'estimated_reclaimable_bytes': None,
                },
            },
            'skipped_by_reason': {'unknown_reason': 1, 'versions_dir_is_symlink': 1},
        }

        # 2. Valid unblocked payload preserves static categories/metrics while stripping extras.
        mode['kind'] = 'valid_unblocked_payload'
        status, _, raw_bytes = _http_request(handle.url, '/api/resources/cleanup-preview')
        assert status == 200
        raw_text = raw_bytes.decode('utf-8')
        for marker in secret_markers:
            assert marker not in raw_text
        assert json.loads(raw_text) == {
            'schema_version': 1,
            'report': 'cleanup_preview',
            'scope': 'project',
            'observed_at': '2026-12-14T12:34:56Z',
            'coverage': 'complete',
            'errors_by_reason': {},
            'blocked': False,
            'candidate_count': 2,
            'logical_bytes': 6144,
            'estimated_reclaimable_bytes': 4096,
            'by_category': {
                'claude_tool_cache': {
                    'candidate_count': 1,
                    'logical_bytes': 4096,
                    'estimated_reclaimable_bytes': 4096,
                },
                'pane_crash_log': {
                    'candidate_count': 1,
                    'logical_bytes': 2048,
                    'estimated_reclaimable_bytes': 0,
                },
            },
            'skipped_by_reason': {'versions_dir_is_symlink': 1},
        }

        mode['kind'] = 'partial_payload'
        status, _, raw_bytes = _http_request(handle.url, '/api/resources/cleanup-preview')
        assert status == 200
        partial = json.loads(raw_bytes)
        assert partial['estimated_reclaimable_bytes'] is None
        assert partial['by_category']['claude_tool_cache']['estimated_reclaimable_bytes'] is None

        # 3. Non-boolean blocked flag fails closed and suppresses reclaim estimate.
        mode['kind'] = 'malformed_blocked_flag'
        status, _, body = _json_request(handle.url, '/api/resources/cleanup-preview')
        assert status == 200
        assert body['blocked'] is True
        assert body['coverage'] == 'partial'
        assert body['estimated_reclaimable_bytes'] is None

        # 4. Exceptions return strictly sanitized HTTP errors with zero sensitive leaks.
        error_cases = (
            ('allowlisted_value', 422, 'project_anchor_symlink'),
            ('arbitrary_value', 422, 'invalid cleanup preview scope'),
            ('allowlisted_runtime_socket', 409, 'daemon_socket_present'),
            ('allowlisted_runtime_delivery', 409, 'pending_delivery'),
            ('allowlisted_runtime_ledger', 409, 'ledger_corrupt'),
            ('arbitrary_runtime', 409, 'cleanup preview rejected'),
            ('permission_error', 500, 'cleanup preview failed'),
            ('os_error', 500, 'cleanup preview failed'),
            ('non_dict', 500, 'cleanup preview failed'),
        )
        for kind, expected_status, expected_error in error_cases:
            mode['kind'] = kind
            status, _, raw_bytes = _http_request(handle.url, '/api/resources/cleanup-preview')
            raw_text = raw_bytes.decode('utf-8')
            assert status == expected_status
            assert json.loads(raw_text) == {'status': 'error', 'error': expected_error}
            for marker in secret_markers:
                assert marker not in raw_text
    finally:
        handle.close()
        thread.join(timeout=2)
    assert not thread.is_alive()
