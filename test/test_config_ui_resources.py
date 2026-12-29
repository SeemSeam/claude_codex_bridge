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


def test_config_ui_storage_reports_are_readonly_and_bound_to_one_project(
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

        status, summary = _json_request(handle.url, '/api/storage/summary')
        assert status == 200
        assert set(summary) == {'total_bytes', 'by_agent'}
        assert 0 < summary['by_agent']['worker1']['bytes'] < 200 * 1024
        for route in ('/api/storage/allocated', '/api/storage/summary'):
            rejected, _ = _http_request(handle.url, route, include_token=False)
            assert rejected == 403
            rejected, _ = _http_request(handle.url, route, raw_query_suffix='project=/elsewhere')
            assert rejected == 400
        assert sentinel.read_bytes() == sentinel_bytes
        assert old_transcript_a.read_bytes() == old_content_a
        assert bound_transcript_a.is_file()
        assert recent_transcript_a.is_file()
        assert old_transcript_b.is_file()
    finally:
        handle.close()
        thread.join(timeout=2)
    assert not thread.is_alive()
