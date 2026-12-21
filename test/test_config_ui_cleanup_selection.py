from __future__ import annotations

import json
import re
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

import pytest

from cli.models import ParsedConfigUiCommand
from cli.services.config_ui import prepare_config_ui
from project.identity_store import ensure_project_identity

_HEX64_RE = re.compile(r'^[0-9a-f]{64}$')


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


def _make_trusted_project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / '.ccb').mkdir(parents=True, exist_ok=True)
    ensure_project_identity(root)
    return root


def _start_ui(
    project_root: Path,
    *,
    cleanup_selection_token_ttl_s: float = 120.0,
    reload_action=None,
):
    handle = prepare_config_ui(
        _context(project_root),
        ParsedConfigUiCommand(project=None, port=0, no_open=True),
        token='test-ui-token',
        idle_timeout_s=30.0,
        reload_action=reload_action or (lambda dry_run: {'status': 'ok', 'dry_run': dry_run}),
        cleanup_selection_token_ttl_s=cleanup_selection_token_ttl_s,
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()
    return handle, thread


def _stop_ui(handle, thread: threading.Thread) -> None:
    handle.close()
    thread.join(timeout=3.0)


def _http_request(
    base_url: str,
    path: str,
    *,
    method: str = 'POST',
    body: bytes | None = None,
    payload: object | None = None,
    token: str | None = None,
    include_token: bool = True,
    raw_query_suffix: str = '',
    headers: dict[str, str] | None = None,
    include_json_content_type: bool = True,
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
    data = body
    if data is None and payload is not None:
        data = json.dumps(payload).encode('utf-8')
    req_headers = {'Origin': f'{parsed.scheme}://{parsed.netloc}'}
    if data is not None and include_json_content_type:
        req_headers['Content-Type'] = 'application/json'
    if headers:
        req_headers.update(headers)
    request = Request(url, data=data, headers=req_headers, method=method)
    try:
        with urlopen(request, timeout=3) as response:
            return response.status, dict(response.headers.items()), response.read()
    except HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read()


def _json_request(
    base_url: str,
    path: str,
    **kwargs,
) -> tuple[int, dict[str, str], dict[str, object]]:
    status, resp_headers, raw = _http_request(base_url, path, **kwargs)
    return status, resp_headers, json.loads(raw.decode('utf-8'))


def test_cleanup_selection_review_and_execute_success_without_digest_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root = _make_trusted_project(tmp_path / 'proj-a')

    import cli.services.cleanup as cleanup_module
    import resource_usage.cleanup_selection as selection_module

    def _forbid_legacy(*_args, **_kwargs):
        raise AssertionError('selective cleanup must never invoke legacy full cleanup')

    monkeypatch.setattr(cleanup_module, 'cleanup_project_storage', _forbid_legacy)
    monkeypatch.setattr(
        cleanup_module,
        'cleanup_current_project_legacy_provider_caches',
        _forbid_legacy,
    )

    internal_digest = 'a' * 64
    review_calls: list[tuple[Path, list[str]]] = []
    execute_calls: list[tuple[Path, list[str], str]] = []

    def _fake_review(project, categories):
        review_calls.append((project.project_root, list(categories)))
        return {
            'categories': sorted(categories),
            'candidate_count': 3,
            'logical_bytes': 4096,
            'estimated_reclaimable_bytes': 4096,
            'digest': internal_digest,
        }

    def _fake_execute(project, categories, digest):
        execute_calls.append((project.project_root, list(categories), digest))
        return {
            'categories': sorted(categories),
            'removed_count': 3,
        }

    monkeypatch.setattr(selection_module, 'review_selection', _fake_review)
    monkeypatch.setattr(selection_module, 'execute_selection', _fake_execute)

    handle, thread = _start_ui(project_root)
    try:
        parsed = urlparse(handle.url)
        same_origin = f'{parsed.scheme}://{parsed.netloc}'
        status, _, review_body = _json_request(
            handle.url,
            '/api/resources/cleanup-review',
            payload={'categories': ['pane_crash_log', 'claude_tool_cache']},
            headers={'Origin': same_origin, 'Sec-Fetch-Site': 'same-origin'},
        )
        assert status == 200
        assert set(review_body) == {
            'categories',
            'candidate_count',
            'logical_bytes',
            'estimated_reclaimable_bytes',
            'token',
        }
        assert 'digest' not in review_body
        assert review_body['categories'] == ['claude_tool_cache', 'pane_crash_log']
        assert review_body['candidate_count'] == 3
        assert review_body['logical_bytes'] == 4096
        assert review_body['estimated_reclaimable_bytes'] == 4096
        token = review_body['token']
        assert isinstance(token, str) and _HEX64_RE.fullmatch(token)
        assert token != internal_digest

        exec_status, _, exec_body = _json_request(
            handle.url,
            '/api/resources/cleanup-execute',
            payload={
                'categories': ['pane_crash_log', 'claude_tool_cache'],
                'token': token,
                'confirm': True,
            },
            headers={'Origin': same_origin, 'Sec-Fetch-Site': 'same-origin'},
        )
        assert exec_status == 200
        assert exec_body == {
            'categories': ['claude_tool_cache', 'pane_crash_log'],
            'removed_count': 3,
        }
        assert len(review_calls) == 1
        assert review_calls[0] == (project_root.resolve(), ['claude_tool_cache', 'pane_crash_log'])
        assert len(execute_calls) == 1
        assert execute_calls[0] == (
            project_root.resolve(),
            ['claude_tool_cache', 'pane_crash_log'],
            internal_digest,
        )

        # Replay of the consumed token must be rejected.
        replay_status, _, _ = _http_request(
            handle.url,
            '/api/resources/cleanup-execute',
            payload={
                'categories': ['claude_tool_cache', 'pane_crash_log'],
                'token': token,
                'confirm': True,
            },
        )
        assert replay_status != 200
        assert len(execute_calls) == 1
    finally:
        _stop_ui(handle, thread)


def test_cleanup_selection_auth_csrf_content_type_size_and_shape_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root = _make_trusted_project(tmp_path / 'proj-guards')

    import resource_usage.cleanup_selection as selection_module

    monkeypatch.setattr(
        selection_module,
        'review_selection',
        lambda project, categories: {
            'categories': sorted(categories),
            'candidate_count': 1,
            'logical_bytes': 10,
            'estimated_reclaimable_bytes': 10,
            'digest': 'b' * 64,
        },
    )
    monkeypatch.setattr(
        selection_module,
        'execute_selection',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError('must not execute')),
    )

    handle, thread = _start_ui(project_root)
    try:
        # Missing / wrong auth token
        for kwargs in (
            {'include_token': False},
            {'token': 'wrong-token'},
        ):
            status, _, _ = _http_request(
                handle.url,
                '/api/resources/cleanup-review',
                payload={'categories': ['pane_crash_log']},
                **kwargs,
            )
            assert status == 403

        # GET not allowed on review/execute
        for path in ('/api/resources/cleanup-review', '/api/resources/cleanup-execute'):
            status, _, _ = _http_request(handle.url, path, method='GET')
            assert status == 404

        # Cross-origin / cross-site / bad Referer
        for bad_headers in (
            {'Origin': ''},
            {'Origin': f'http://localhost:{urlparse(handle.url).port}'},
            {'Origin': 'http://evil.example'},
            {'Origin': 'null'},
            {'Sec-Fetch-Site': 'cross-site'},
            {'Sec-Fetch-Mode': 'no-cors'},
            {'Referer': 'http://evil.example/page'},
        ):
            status, _, _ = _http_request(
                handle.url,
                '/api/resources/cleanup-review',
                payload={'categories': ['pane_crash_log']},
                headers=bad_headers,
            )
            assert status == 403

        # Non-JSON Content-Type rejected
        for ct in ('text/plain', 'application/x-www-form-urlencoded'):
            status, _, _ = _http_request(
                handle.url,
                '/api/resources/cleanup-review',
                body=b'{"categories":["pane_crash_log"]}',
                headers={'Content-Type': ct},
                include_json_content_type=False,
            )
            assert status == 415

        # Oversized body rejected
        status, _, _ = _http_request(
            handle.url,
            '/api/resources/cleanup-review',
            body=b'{' + b' ' * 5000 + b'}',
        )
        assert status == 413

        # Extra query param rejected
        status, _, _ = _http_request(
            handle.url,
            '/api/resources/cleanup-review',
            payload={'categories': ['pane_crash_log']},
            raw_query_suffix='project=/tmp/other',
        )
        assert status == 400

        status, _, _ = _http_request(
            handle.url, '/api/resources/cleanup-review',
            body=b'{"categories":[],"categories":["pane_crash_log"]}',
        )
        assert status == 400

        # Invalid review shapes / categories
        for bad_payload in (
            {},
            {'categories': []},
            {'categories': ['pane_crash_log'], 'extra': 1},
            {'categories': ['omp_cache']},
            {'categories': ['legacy_claude_cache']},
            {'categories': ['pane_crash_log', 'pane_crash_log']},
            {'categories': 'pane_crash_log'},
        ):
            status, _, _ = _http_request(
                handle.url,
                '/api/resources/cleanup-review',
                payload=bad_payload,
            )
            assert status != 200

        # Invalid execute shapes (including preview-direct-execute with fabricated token)
        for bad_exec in (
            {'categories': ['pane_crash_log'], 'token': 'c' * 64, 'confirm': False},
            {'categories': ['pane_crash_log'], 'token': 'c' * 64, 'confirm': 'true'},
            {'categories': ['pane_crash_log'], 'token': 'c' * 64},
            {'categories': ['pane_crash_log'], 'token': 'not-hex', 'confirm': True},
            {
                'categories': ['pane_crash_log'],
                'token': 'c' * 64,
                'confirm': True,
                'digest': 'b' * 64,
            },
            {'categories': ['pane_crash_log'], 'token': 'c' * 64, 'confirm': True},
        ):
            status, _, _ = _http_request(
                handle.url,
                '/api/resources/cleanup-execute',
                payload=bad_exec,
            )
            assert status != 200
    finally:
        _stop_ui(handle, thread)


def test_cleanup_selection_expiry_wrong_project_category_mismatch_and_config_invalidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    proj_a = _make_trusted_project(tmp_path / 'proj-a')
    proj_b = _make_trusted_project(tmp_path / 'proj-b')

    import resource_usage.cleanup_selection as selection_module

    executed: list[str] = []
    monkeypatch.setattr(
        selection_module,
        'review_selection',
        lambda project, categories: {
            'categories': sorted(categories),
            'candidate_count': 2,
            'logical_bytes': 128,
            'estimated_reclaimable_bytes': 128,
            'digest': 'd' * 64,
        },
    )
    monkeypatch.setattr(
        selection_module,
        'execute_selection',
        lambda project, categories, digest: (
            executed.append(digest) or {'categories': sorted(categories), 'removed_count': 2}
        ),
    )

    # 1. Expired token rejected
    handle_short, thread_short = _start_ui(proj_a, cleanup_selection_token_ttl_s=0.05)
    try:
        st, _, body = _json_request(
            handle_short.url,
            '/api/resources/cleanup-review',
            payload={'categories': ['claude_tool_cache']},
        )
        assert st == 200
        time.sleep(0.08)
        exec_st, _, _ = _http_request(
            handle_short.url,
            '/api/resources/cleanup-execute',
            payload={
                'categories': ['claude_tool_cache'],
                'token': body['token'],
                'confirm': True,
            },
        )
        assert exec_st != 200
    finally:
        _stop_ui(handle_short, thread_short)

    # 2. Wrong project (cross-instance token), category mismatch, and config reload invalidation
    handle_a, thread_a = _start_ui(proj_a)
    handle_b, thread_b = _start_ui(proj_b)
    try:
        st, _, rev_a = _json_request(
            handle_a.url,
            '/api/resources/cleanup-review',
            payload={'categories': ['claude_tool_cache']},
        )
        assert st == 200
        token_a = rev_a['token']

        # Token from project A rejected on project B
        st_b, _, _ = _http_request(
            handle_b.url,
            '/api/resources/cleanup-execute',
            payload={'categories': ['claude_tool_cache'], 'token': token_a, 'confirm': True},
        )
        assert st_b != 200

        # Mismatched categories rejected (and consumes token)
        st_mismatch, _, _ = _http_request(
            handle_a.url,
            '/api/resources/cleanup-execute',
            payload={'categories': ['pane_crash_log'], 'token': token_a, 'confirm': True},
        )
        assert st_mismatch != 200

        # A later review replaces the earlier approval even for an unchanged tree.
        selection = {'categories': ['claude_tool_cache']}
        _, _, first = _json_request(handle_a.url, '/api/resources/cleanup-review', payload=selection)
        _, _, second = _json_request(handle_a.url, '/api/resources/cleanup-review', payload=selection)
        assert first['token'] != second['token']
        st, _, _ = _http_request(handle_a.url, '/api/resources/cleanup-execute',
                                payload={**selection, 'token': first['token'], 'confirm': True})
        assert st == 409

        # Config reload invalidates pending review token
        st2, _, rev_a2 = _json_request(
            handle_a.url,
            '/api/resources/cleanup-review',
            payload={'categories': ['gemini_tool_cache']},
        )
        assert st2 == 200
        _http_request(
            handle_a.url,
            '/api/reload',
            payload={'dry_run': True},
        )
        st_after_reload, _, _ = _http_request(
            handle_a.url,
            '/api/resources/cleanup-execute',
            payload={
                'categories': ['gemini_tool_cache'],
                'token': rev_a2['token'],
                'confirm': True,
            },
        )
        assert st_after_reload != 200
        assert executed == []
    finally:
        _stop_ui(handle_a, thread_a)
        _stop_ui(handle_b, thread_b)


def test_cleanup_selection_rejects_project_entity_or_identity_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root = _make_trusted_project(tmp_path / 'proj-swap')

    import resource_usage.cleanup_selection as selection_module

    monkeypatch.setattr(
        selection_module,
        'review_selection',
        lambda project, categories: {
            'categories': sorted(categories),
            'candidate_count': 1,
            'logical_bytes': 64,
            'estimated_reclaimable_bytes': 64,
            'digest': 'e' * 64,
        },
    )
    monkeypatch.setattr(
        selection_module,
        'execute_selection',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError('must not execute')),
    )

    handle, thread = _start_ui(project_root)
    try:
        st, _, rev = _json_request(
            handle.url,
            '/api/resources/cleanup-review',
            payload={'categories': ['claude_version_cache']},
        )
        assert st == 200

        # Replace project_root with a new directory inode
        backup = tmp_path / 'proj-swap-old'
        shutil.move(str(project_root), str(backup))
        _make_trusted_project(project_root)

        exec_st, _, _ = _http_request(
            handle.url,
            '/api/resources/cleanup-execute',
            payload={
                'categories': ['claude_version_cache'],
                'token': rev['token'],
                'confirm': True,
            },
        )
        assert exec_st != 200
    finally:
        _stop_ui(handle, thread)


def test_cleanup_selection_concurrency_errors_and_no_path_leakage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _isolate_home(monkeypatch, tmp_path)
    project_root = _make_trusted_project(tmp_path / 'proj-busy')

    import resource_usage.cleanup_selection as selection_module

    entered = threading.Event()
    release = threading.Event()

    def _blocking_review(project, categories):
        entered.set()
        release.wait(timeout=3.0)
        return {
            'categories': sorted(categories),
            'candidate_count': 1,
            'logical_bytes': 16,
            'estimated_reclaimable_bytes': 16,
            'digest': 'f' * 64,
        }

    monkeypatch.setattr(selection_module, 'review_selection', _blocking_review)

    handle, thread = _start_ui(project_root)
    try:
        first_result: list[int] = []

        def _first():
            st, _, _ = _http_request(
                handle.url,
                '/api/resources/cleanup-review',
                payload={'categories': ['pane_crash_log']},
            )
            first_result.append(st)

        worker = threading.Thread(target=_first, daemon=True)
        worker.start()
        assert entered.wait(timeout=2.0)

        busy_status, _, _ = _http_request(
            handle.url,
            '/api/resources/cleanup-review',
            payload={'categories': ['pane_crash_log']},
        )
        assert busy_status != 200

        release.set()
        worker.join(timeout=3.0)
        assert first_result == [200]

        # SelectionError codes return non-200
        for code in (
            'invalid_selection',
            'blocked',
            'stale',
            'busy',
            'unsupported',
            'partial',
            'error',
        ):
            monkeypatch.setattr(
                selection_module,
                'review_selection',
                lambda _p, _c, _code=code: (_ for _ in ()).throw(
                    selection_module.SelectionError(_code)
                ),
            )
            st, _, _ = _http_request(
                handle.url,
                '/api/resources/cleanup-review',
                payload={'categories': ['pane_crash_log']},
            )
            assert st != 200

        # Unexpected exception must not leak filesystem paths
        secret_path = str(project_root / 'secret-subdir')
        monkeypatch.setattr(
            selection_module,
            'review_selection',
            lambda _p, _c: (_ for _ in ()).throw(OSError(f'boom at {secret_path}')),
        )
        st, _, raw = _http_request(
            handle.url,
            '/api/resources/cleanup-review',
            payload={'categories': ['pane_crash_log']},
        )
        assert st != 200
        assert secret_path.encode('utf-8') not in raw
        assert str(project_root).encode('utf-8') not in raw
    finally:
        _stop_ui(handle, thread)
