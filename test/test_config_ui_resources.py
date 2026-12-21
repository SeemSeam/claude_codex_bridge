from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

import pytest

from cli.models import ParsedConfigUiCommand
from cli.services.config_ui import config_ui_asset_path, prepare_config_ui
from project.identity_store import ensure_project_identity
from storage.paths import PathLayout


def _context(project_root: Path):
    return SimpleNamespace(project=SimpleNamespace(project_root=project_root))


def _write_at_age(path: Path, *, age_days: int, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    modified = time.time() - age_days * 24 * 60 * 60
    os.utime(path, (modified, modified))
    return path


def _codex_rollout_bytes(session_id: str, *, cwd: Path, body_message: str) -> bytes:
    header = json.dumps(
        {'type': 'session_meta', 'payload': {'id': session_id, 'cwd': str(cwd.resolve())}}
    )
    body = json.dumps({'type': 'message', 'content': body_message})
    return f'{header}\n{body}\n'.encode('utf-8')


def _http_request(
    base_url: str,
    path: str,
    *,
    method: str = 'GET',
    payload: dict[str, object] | None = None,
    token: str | None = None,
    include_token: bool = True,
    raw_query_suffix: str = '',
) -> tuple[int, bytes]:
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
            return response.status, response.read()
    except HTTPError as exc:
        return exc.code, exc.read()


def _json_request(
    base_url: str,
    path: str,
    *,
    method: str = 'GET',
    payload: dict[str, object] | None = None,
    token: str | None = None,
    include_token: bool = True,
    raw_query_suffix: str = '',
) -> tuple[int, dict[str, object]]:
    status, body = _http_request(
        base_url,
        path,
        method=method,
        payload=payload,
        token=token,
        include_token=include_token,
        raw_query_suffix=raw_query_suffix,
    )
    return status, json.loads(body.decode('utf-8'))


def test_config_ui_real_isolated_storage_allocated_and_history_lifecycle_and_scope(
    tmp_path: Path,
) -> None:
    project_a = tmp_path / 'project-a'
    project_b = tmp_path / 'project-b'
    sentinel = tmp_path / 'outside-sentinel.txt'
    sentinel_bytes = b'outside-sentinel-content'
    sentinel.write_bytes(sentinel_bytes)

    layout_a = PathLayout(project_a)
    layout_a.ccb_dir.mkdir(parents=True, exist_ok=True)
    identity_a = ensure_project_identity(project_a)
    (layout_a.ccb_dir / 'ccb.config').write_text('worker1:codex\n', encoding='utf-8')
    codex_a_home = layout_a.agent_provider_state_dir('worker1', 'codex') / 'home'
    old_content_a = _codex_rollout_bytes(
        'old-session',
        cwd=project_a,
        body_message='old-secret-transcript',
    )
    old_transcript_a = _write_at_age(
        codex_a_home / 'sessions/2025/01/01/rollout-old.jsonl',
        age_days=120,
        content=old_content_a,
    )
    bound_transcript_a = _write_at_age(
        codex_a_home / 'sessions/2025/02/01/rollout-bound.jsonl',
        age_days=110,
        content=_codex_rollout_bytes(
            'bound-session',
            cwd=project_a,
            body_message='bound-transcript',
        ),
    )
    recent_transcript_a = _write_at_age(
        codex_a_home / 'sessions/2026/12/01/rollout-recent.jsonl',
        age_days=2,
        content=_codex_rollout_bytes(
            'recent-session',
            cwd=project_a,
            body_message='recent-transcript',
        ),
    )
    (layout_a.ccb_dir / '.codex-worker1-session').write_text(
        json.dumps(
            {
                'agent_name': 'worker1',
                'ccb_project_id': identity_a.project_id,
                'codex_session_id': 'bound-session',
                'codex_session_path': str(bound_transcript_a.resolve()),
            }
        ),
        encoding='utf-8',
    )

    layout_b = PathLayout(project_b)
    layout_b.ccb_dir.mkdir(parents=True, exist_ok=True)
    ensure_project_identity(project_b)
    (layout_b.ccb_dir / 'ccb.config').write_text('worker1:codex\n', encoding='utf-8')
    codex_b_home = layout_b.agent_provider_state_dir('worker1', 'codex') / 'home'
    old_transcript_b = _write_at_age(
        codex_b_home / 'sessions/2025/01/01/rollout-b-old.jsonl',
        age_days=120,
        content=_codex_rollout_bytes(
            'project-b-old',
            cwd=project_b,
            body_message='B' * (256 * 1024),
        ),
    )

    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>resources</title>', encoding='utf-8')
    handle = prepare_config_ui(
        _context(project_a),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='isolated-token',
        idle_timeout_s=2.0,
        reload_action=lambda _dry_run: {'status': 'unused'},
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()

    try:
        # 1. GET /api/storage/allocated stays strictly within project_a
        status, allocated = _json_request(handle.url, '/api/storage/allocated')
        assert status == 200
        assert allocated['schema_version'] == 1
        assert allocated['report'] == 'storage_allocated'
        assert allocated['scope'] == 'project'
        assert allocated['coverage'] in {'complete', 'partial', 'unsupported'}
        assert isinstance(allocated['observed_at'], str) and allocated['observed_at']
        assert isinstance(allocated['errors_by_reason'], dict)
        assert isinstance(allocated['logical_bytes'], int) and allocated['logical_bytes'] > 0
        assert allocated['logical_bytes'] < 200 * 1024
        assert allocated['allocated_bytes'] is None or isinstance(allocated['allocated_bytes'], int)
        assert allocated['directory_bytes'] is None or isinstance(allocated['directory_bytes'], int)
        assert allocated['shared_bytes'] is None or isinstance(allocated['shared_bytes'], int)
        assert isinstance(allocated['file_count'], int) and allocated['file_count'] >= 3
        assert isinstance(allocated['by_agent'], dict)
        assert isinstance(allocated['by_class'], dict)
        assert isinstance(allocated['by_provider'], dict)
        allocated_text = json.dumps(allocated)
        assert str(project_a) not in allocated_text
        assert str(project_b) not in allocated_text
        assert 'outside-sentinel' not in allocated_text

        # 2. GET /api/storage/history scans project_a once with 7/30/90 windows
        status, history = _json_request(handle.url, '/api/storage/history')
        assert status == 200
        assert history['coverage'] in {'complete', 'partial', 'unsupported'}
        assert isinstance(history['generated_at'], str) and history['generated_at']
        assert isinstance(history['errors_by_reason'], dict)
        rows = {row['agent']: row for row in history['agents']}
        assert 'worker1' in rows
        worker = rows['worker1']
        assert 'codex' in worker['providers']
        assert worker['status'] in {'mounted', 'unmounted', 'unknown'}
        assert worker['history_count'] == 3
        assert set(worker['windows']) == {'7', '30', '90'}
        assert worker['windows']['30']['candidate_count'] == 1
        assert worker['windows']['90']['candidate_count'] == 1
        assert worker['windows']['30']['protected_count'] >= 1
        assert (
            worker['windows']['30']['protected_count'] + worker['windows']['30']['recent_count']
            == 2
        )
        history_text = json.dumps(history)
        assert str(project_a) not in history_text
        assert 'old-secret-transcript' not in history_text

        # 3. Legacy cleanup without preview_id is rejected with zero deletions
        status, legacy_error = _json_request(
            handle.url,
            '/api/storage/history/cleanup',
            method='POST',
            payload={'agent': 'worker1', 'retention_days': 30},
        )
        assert status == 400
        assert legacy_error['status'] == 'error'
        assert old_transcript_a.exists()

        # 4. Preview single agent and execute bounded cleanup with preview_id + ids
        status, preview = _json_request(
            handle.url,
            '/api/storage/history/preview',
            method='POST',
            payload={'agent': 'worker1', 'retention_days': 30},
        )
        assert status == 200
        assert isinstance(preview['preview_id'], str) and preview['preview_id']
        assert preview['agent'] == 'worker1'
        assert preview['retention_days'] == 30
        assert isinstance(preview['has_more'], bool)
        assert len(preview['candidates']) == 1
        candidate = preview['candidates'][0]
        assert candidate['provider'] == 'codex'
        assert candidate['size_bytes'] == len(old_content_a)
        assert str(project_a) not in json.dumps(preview)

        status, cleaned = _json_request(
            handle.url,
            '/api/storage/history/cleanup',
            method='POST',
            payload={'preview_id': preview['preview_id'], 'ids': [candidate['id']]},
        )
        assert status == 200
        assert cleaned['deleted_count'] == 1
        assert cleaned['deleted_bytes'] == candidate['size_bytes']
        assert cleaned['skipped_count'] == 0

        # Only selected eligible candidate in project_a was deleted; protected/project_b/sentinel untouched
        assert not old_transcript_a.exists()
        assert bound_transcript_a.exists()
        assert recent_transcript_a.exists()
        assert old_transcript_b.exists()
        assert sentinel.read_bytes() == sentinel_bytes

        # 5. Replaying a consumed preview_id is rejected
        status, replay_error = _json_request(
            handle.url,
            '/api/storage/history/cleanup',
            method='POST',
            payload={'preview_id': preview['preview_id'], 'ids': [candidate['id']]},
        )
        assert status == 409
        assert replay_error['status'] == 'error'
    finally:
        handle.close()
        thread.join(timeout=2)
    assert not thread.is_alive()


def test_config_ui_storage_routes_enforce_auth_and_reject_invalid_requests(tmp_path: Path) -> None:
    project_root = tmp_path / 'repo-guard'
    (project_root / '.ccb').mkdir(parents=True)
    invocations: list[str] = []

    class _RecordingHistoryManager:
        def scan(self) -> dict[str, object]:
            invocations.append('scan')
            return {'coverage': 'complete', 'generated_at': '2026-12-14T00:00:00Z', 'errors_by_reason': {}, 'agents': []}

        def preview(self, agent: str, retention_days: int) -> dict[str, object]:
            invocations.append(f'preview:{agent}:{retention_days}')
            return {'preview_id': 'p1', 'agent': agent, 'retention_days': retention_days, 'candidates': [], 'has_more': False}

        def cleanup(self, preview_id: str, ids: list[str]) -> dict[str, object]:
            invocations.append(f'cleanup:{preview_id}:{ids}')
            return {'deleted_count': 0, 'deleted_bytes': 0, 'skipped_count': 0}

    def _allocated() -> dict[str, object]:
        invocations.append('allocated')
        return {'schema_version': 1, 'report': 'storage_allocated'}

    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>guard</title>', encoding='utf-8')
    handle = prepare_config_ui(
        _context(project_root),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='secret-token',
        idle_timeout_s=2.0,
        reload_action=lambda _dry_run: {'status': 'unused'},
        history_manager=_RecordingHistoryManager(),
        allocated_scan_action=_allocated,
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()

    try:
        # Auth failures on every storage route (missing, wrong, duplicate token)
        for method, path, body in (
            ('GET', '/api/storage/allocated', None),
            ('GET', '/api/storage/history', None),
            ('POST', '/api/storage/history/preview', {'agent': 'worker1', 'retention_days': 30}),
            ('POST', '/api/storage/history/cleanup', {'preview_id': 'p1', 'ids': ['c1']}),
        ):
            status, _ = _http_request(handle.url, path, method=method, payload=body, include_token=False)
            assert status == 403
            status, _ = _http_request(handle.url, path, method=method, payload=body, token='wrong-token')
            assert status == 403
            status, _ = _http_request(
                handle.url,
                path,
                method=method,
                payload=body,
                raw_query_suffix='token=extra',
            )
            assert status == 403
            status, _ = _http_request(handle.url, path, method=method, payload=body, token='中文令牌')
            assert status == 403
            status, _ = _http_request(
                handle.url,
                path,
                method=method,
                payload=body,
                include_token=False,
                raw_query_suffix='token=%FF',
            )
            assert status == 403

        # Unsupported query parameters on GET and POST storage routes
        for method, path, body in (
            ('GET', '/api/storage/allocated?project=/etc', None),
            ('GET', '/api/storage/allocated?scope=global', None),
            ('GET', '/api/storage/history?retention_days=30&agent=worker1', None),
            ('GET', '/api/storage/history?project=/etc', None),
            ('POST', '/api/storage/history/preview?project=/etc', {'agent': 'worker1', 'retention_days': 30}),
            ('POST', '/api/storage/history/cleanup?project=/etc', {'preview_id': 'p1', 'ids': ['c1']}),
        ):
            status, err = _json_request(handle.url, path, method=method, payload=body)
            assert status == 400
            assert err['status'] == 'error'

        # Invalid preview payloads
        for bad_preview, expected_status in (
            ({'agent': 'all', 'retention_days': 30}, 422),
            ({'agent': '  ', 'retention_days': 30}, 422),
            ({'agent': '../escape', 'retention_days': 30}, 422),
            ({'agent': 'a/b', 'retention_days': 30}, 422),
            ({'agent': 123, 'retention_days': 30}, 400),
            ({'agent': 'worker1'}, 400),
            ({'agent': 'worker1', 'retention_days': True}, 400),
            ({'agent': 'worker1', 'retention_days': '30'}, 400),
            ({'agent': 'worker1', 'retention_days': 14}, 422),
            ({'agent': 'worker1', 'retention_days': 30, 'project': '/tmp'}, 400),
        ):
            status, err = _json_request(
                handle.url,
                '/api/storage/history/preview',
                method='POST',
                payload=bad_preview,
            )
            assert status == expected_status
            assert err['status'] == 'error'

        # Invalid and legacy cleanup payloads
        for bad_cleanup, expected_status in (
            ({}, 400),
            ({'retention_days': 30, 'agent': 'worker1'}, 400),
            ({'preview_id': 'p1', 'ids': ['c1'], 'agent': 'worker1'}, 400),
            ({'preview_id': 'p1', 'ids': ['c1'], 'paths': ['/etc/passwd']}, 400),
            ({'preview_id': '   ', 'ids': ['c1']}, 400),
            ({'preview_id': 42, 'ids': ['c1']}, 400),
            ({'preview_id': 'p1', 'ids': 'c1'}, 400),
            ({'preview_id': 'p1', 'ids': []}, 422),
            ({'preview_id': 'p1', 'ids': ['']}, 400),
            ({'preview_id': 'p1', 'ids': ['c1', 'c1']}, 400),
        ):
            status, err = _json_request(
                handle.url,
                '/api/storage/history/cleanup',
                method='POST',
                payload=bad_cleanup,
            )
            assert status == expected_status
            assert err['status'] == 'error'

        # Wrong HTTP methods
        for method, path, body in (
            ('POST', '/api/storage/allocated', {}),
            ('POST', '/api/storage/history', {}),
            ('GET', '/api/storage/history/preview', None),
            ('GET', '/api/storage/history/cleanup', None),
        ):
            status, _ = _http_request(handle.url, path, method=method, payload=body)
            assert status == 404

        assert invocations == []
    finally:
        handle.close()
        thread.join(timeout=2)
    assert not thread.is_alive()


def test_config_ui_storage_prevents_reentrant_scans_and_keeps_locks_independent(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / 'repo-reentrant'
    (project_root / '.ccb').mkdir(parents=True)

    allocated_entered = threading.Event()
    allocated_release = threading.Event()
    history_entered = threading.Event()
    history_release = threading.Event()
    cleanup_entered = threading.Event()
    cleanup_release = threading.Event()
    reload_entered = threading.Event()
    reload_release = threading.Event()
    counts = {'allocated': 0, 'scan': 0, 'preview': 0, 'cleanup': 0, 'reload': 0}

    def _blocking_reload(_dry_run: bool) -> dict[str, object]:
        counts['reload'] += 1
        reload_entered.set()
        assert reload_release.wait(timeout=3.0)
        return {'status': 'ok'}
    def _blocking_allocated() -> dict[str, object]:
        counts['allocated'] += 1
        allocated_entered.set()
        assert allocated_release.wait(timeout=3.0)
        return {'schema_version': 1, 'report': 'storage_allocated'}

    class _BlockingHistoryManager:
        def scan(self) -> dict[str, object]:
            counts['scan'] += 1
            if counts['scan'] == 1:
                return {'coverage': 'complete', 'generated_at': '2026-12-14T00:00:00Z', 'errors_by_reason': {}, 'agents': []}
            history_entered.set()
            assert history_release.wait(timeout=3.0)
            return {'coverage': 'complete', 'generated_at': '2026-12-14T00:00:00Z', 'errors_by_reason': {}, 'agents': []}

        def preview(self, agent: str, retention_days: int) -> dict[str, object]:
            counts['preview'] += 1
            return {'preview_id': 'p1', 'agent': agent, 'retention_days': retention_days, 'candidates': [], 'has_more': False}

        def cleanup(self, preview_id: str, ids: list[str]) -> dict[str, object]:
            counts['cleanup'] += 1
            cleanup_entered.set()
            assert cleanup_release.wait(timeout=3.0)
            return {'deleted_count': len(ids), 'deleted_bytes': 10, 'skipped_count': 0}

    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>locks</title>', encoding='utf-8')
    handle = prepare_config_ui(
        _context(project_root),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='lock-token',
        idle_timeout_s=3.0,
        reload_action=_blocking_reload,
        history_manager=_BlockingHistoryManager(),
        allocated_scan_action=_blocking_allocated,
    )
    server_thread = threading.Thread(target=handle.serve_forever, daemon=True)
    server_thread.start()

    try:
        # 1. Allocated scan blocks concurrent allocated scan, but does NOT block history scan
        first_alloc_result: list[tuple[int, dict[str, object]]] = []
        t1 = threading.Thread(
            target=lambda: first_alloc_result.append(_json_request(handle.url, '/api/storage/allocated'))
        )
        t1.start()
        assert allocated_entered.wait(timeout=2.0)

        status_second, body_second = _json_request(handle.url, '/api/storage/allocated')
        assert status_second == 409
        assert body_second['status'] == 'error'
        assert counts['allocated'] == 1

        # Independent history scan still succeeds while allocated scan is running
        status_hist, _ = _json_request(handle.url, '/api/storage/history')
        assert status_hist == 200
        assert counts['scan'] == 1

        allocated_release.set()
        t1.join(timeout=2.0)
        assert first_alloc_result[0][0] == 200

        # 2. History scan blocks concurrent history scan and preview
        first_hist_result: list[tuple[int, dict[str, object]]] = []
        t2 = threading.Thread(
            target=lambda: first_hist_result.append(_json_request(handle.url, '/api/storage/history'))
        )
        t2.start()
        assert history_entered.wait(timeout=2.0)

        status_dup_hist, body_dup_hist = _json_request(handle.url, '/api/storage/history')
        assert status_dup_hist == 409
        assert body_dup_hist['status'] == 'error'

        status_concurrent_preview, body_concurrent_preview = _json_request(
            handle.url,
            '/api/storage/history/preview',
            method='POST',
            payload={'agent': 'worker1', 'retention_days': 30},
        )
        assert status_concurrent_preview == 409
        assert body_concurrent_preview['status'] == 'error'
        assert counts['scan'] == 2
        assert counts['preview'] == 0

        history_release.set()
        t2.join(timeout=2.0)
        assert first_hist_result[0][0] == 200

        # 3. Concurrent cleanup double-click is rejected without re-entering cleanup
        first_cleanup_result: list[tuple[int, dict[str, object]]] = []
        t3 = threading.Thread(
            target=lambda: first_cleanup_result.append(
                _json_request(
                    handle.url,
                    '/api/storage/history/cleanup',
                    method='POST',
                    payload={'preview_id': 'p1', 'ids': ['c1']},
                )
            )
        )
        t3.start()
        assert cleanup_entered.wait(timeout=2.0)

        status_double_click, body_double_click = _json_request(
            handle.url,
            '/api/storage/history/cleanup',
            method='POST',
            payload={'preview_id': 'p1', 'ids': ['c1']},
        )
        assert status_double_click == 409
        assert body_double_click['status'] == 'error'
        assert counts['cleanup'] == 1

        cleanup_release.set()
        t3.join(timeout=2.0)
        assert first_cleanup_result[0][0] == 200

        # 4. History cleanup shares mutation_lock with config reload/write and rejects non-blocking
        reload_result: list[tuple[int, dict[str, object]]] = []
        t4 = threading.Thread(
            target=lambda: reload_result.append(
                _json_request(
                    handle.url,
                    '/api/reload',
                    method='POST',
                    payload={'dry_run': True, 'expected_digest': None},
                )
            )
        )
        t4.start()
        assert reload_entered.wait(timeout=2.0)

        status_during_reload, body_during_reload = _json_request(
            handle.url,
            '/api/storage/history/cleanup',
            method='POST',
            payload={'preview_id': 'p1', 'ids': ['c1']},
        )
        assert status_during_reload == 409
        assert body_during_reload['status'] == 'error'
        assert counts['cleanup'] == 1

        reload_release.set()
        t4.join(timeout=2.0)
        assert reload_result[0][0] == 200
    finally:
        allocated_release.set()
        history_release.set()
        cleanup_release.set()
        reload_release.set()
        handle.close()
        server_thread.join(timeout=2)
    assert not server_thread.is_alive()


def test_config_ui_storage_sanitizes_errors_and_unexpected_exceptions(tmp_path: Path) -> None:
    project_root = tmp_path / 'private-user-repo'
    (project_root / '.ccb').mkdir(parents=True)
    mode = {'allocated': 'oserror', 'scan': 'oserror', 'preview': 'allowlisted', 'cleanup': 'allowlisted'}

    def _failing_allocated() -> dict[str, object]:
        if mode['allocated'] == 'allowlisted':
            raise ValueError(f'project_anchor_symlink: leaked {project_root}/secret.db')
        if mode['allocated'] == 'arbitrary':
            raise ValueError(f'cannot resolve {project_root}/secret.db')
        raise PermissionError(f'denied: {project_root}/.ccb/auth.db token=super-secret-value')

    class _FailingHistoryManager:
        def scan(self) -> dict[str, object]:
            if mode['scan'] == 'secret':
                raise ValueError('failed with Authorization: Bearer secret-jwt-token')
            raise PermissionError('denied reading /home/alice/private/.ccb/sessions/rollout-secret.jsonl')

        def preview(self, _agent: str, _retention_days: int) -> dict[str, object]:
            if mode['preview'] == 'allowlisted':
                raise ValueError(f'unknown_agent: {project_root}/.ccb/state/auth.sqlite3')
            if mode['preview'] == 'arbitrary':
                raise ValueError(f'invalid agent state under {project_root}/.ccb/state/auth.sqlite3')
            raise RuntimeError('provider blocked at C:\\Users\\alice\\secret.jsonl')

        def cleanup(self, _preview_id: str, _ids: list[str]) -> dict[str, object]:
            if mode['cleanup'] == 'allowlisted':
                raise RuntimeError('preview_expired: stale /home/alice/secret.jsonl')
            if mode['cleanup'] == 'arbitrary':
                raise RuntimeError('preview expired for .ccb/state/agents/worker1/codex/secret.jsonl')
            raise OSError(f'unlink failed on {project_root}/private.jsonl')

    page = tmp_path / 'index.html'
    page.write_text('<!doctype html><title>sanitize</title>', encoding='utf-8')
    handle = prepare_config_ui(
        _context(project_root),
        ParsedConfigUiCommand(project=None),
        asset_path=page,
        token='sanitize-token',
        idle_timeout_s=2.0,
        reload_action=lambda _dry_run: {'status': 'unused'},
        history_manager=_FailingHistoryManager(),
        allocated_scan_action=_failing_allocated,
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()

    try:
        status, err = _json_request(handle.url, '/api/storage/allocated')
        assert status == 500
        assert err == {'status': 'error', 'error': 'allocated storage scan failed'}

        mode['allocated'] = 'allowlisted'
        status, err = _json_request(handle.url, '/api/storage/allocated')
        assert status == 422
        assert err == {'status': 'error', 'error': 'project_anchor_symlink'}

        mode['allocated'] = 'arbitrary'
        status, err = _json_request(handle.url, '/api/storage/allocated')
        assert status == 422
        assert err == {'status': 'error', 'error': 'invalid storage scope'}

        status, err = _json_request(handle.url, '/api/storage/history')
        assert status == 500
        assert err == {'status': 'error', 'error': 'history scan failed'}

        mode['scan'] = 'secret'
        status, err = _json_request(handle.url, '/api/storage/history')
        assert status == 422
        assert err == {'status': 'error', 'error': 'invalid history scan request'}

        status, err = _json_request(
            handle.url,
            '/api/storage/history/preview',
            method='POST',
            payload={'agent': 'worker1', 'retention_days': 30},
        )
        assert status == 422
        assert err == {'status': 'error', 'error': 'unknown_agent'}

        mode['preview'] = 'arbitrary'
        status, err = _json_request(
            handle.url,
            '/api/storage/history/preview',
            method='POST',
            payload={'agent': 'worker1', 'retention_days': 30},
        )
        assert status == 422
        assert err == {'status': 'error', 'error': 'invalid history preview request'}

        mode['preview'] = 'runtime'
        status, err = _json_request(
            handle.url,
            '/api/storage/history/preview',
            method='POST',
            payload={'agent': 'worker1', 'retention_days': 30},
        )
        assert status == 409
        assert err == {'status': 'error', 'error': 'history preview rejected'}

        status, err = _json_request(
            handle.url,
            '/api/storage/history/cleanup',
            method='POST',
            payload={'preview_id': 'p1', 'ids': ['c1']},
        )
        assert status == 409
        assert err == {'status': 'error', 'error': 'preview_expired'}

        mode['cleanup'] = 'arbitrary'
        status, err = _json_request(
            handle.url,
            '/api/storage/history/cleanup',
            method='POST',
            payload={'preview_id': 'p1', 'ids': ['c1']},
        )
        assert status == 409
        assert err == {'status': 'error', 'error': 'history cleanup rejected'}

        mode['cleanup'] = 'oserror'
        status, err = _json_request(
            handle.url,
            '/api/storage/history/cleanup',
            method='POST',
            payload={'preview_id': 'p1', 'ids': ['c1']},
        )
        assert status == 500
        assert err == {'status': 'error', 'error': 'history cleanup failed'}
    finally:
        handle.close()
        thread.join(timeout=2)
    assert not thread.is_alive()

