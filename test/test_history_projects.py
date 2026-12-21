from __future__ import annotations

import json
import os
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

from cli.models import ParsedConfigUiCommand
from cli.services.config_ui import prepare_config_ui
from mobile_gateway.project_registry import publish_mobile_gateway_project
from project.identity_store import (
    PROJECT_IDENTITY_FILENAME,
    ensure_project_identity,
    load_project_identity,
)

_BUSY = {'status': 'error', 'error': 'history operation is already in progress'}
_STALE = {'status': 'error', 'error': 'project_binding_mismatch'}
_SCAN = '/api/storage/history/scan'
_PREVIEW = '/api/storage/history/preview'
_CLEANUP = '/api/storage/history/cleanup'
_PROJECTS = '/api/storage/history/projects'
_AGE_POLICY = {'mode': 'age', 'retention_days': 14, 'keep_last': 1, 'provider': 'all'}
_SCAN_RESULT = {
    'coverage': 'complete',
    'generated_at': '2026-12-14T00:00:00Z',
    'errors_by_reason': {},
    'available_providers': ['codex'],
    'agents': [
        {
            'agent': 'worker1',
            'providers': ['codex'],
            'status': 'unmounted',
            'history_bytes': 30,
            'history_count': 3,
            'windows': {},
            'selection': {'protected_count': 2, 'recent_count': 0, 'candidate_count': 1, 'blocked_reason': None},
        },
    ],
}
_PREVIEW_RESULT = {
    'preview_id': 'prev-1',
    'expires_at': '2026-12-14T00:02:00Z',
    'agent': 'worker1',
    'retention_days': 14,
    'mode': 'age',
    'keep_last': 1,
    'provider': 'all',
    'retained_count': 2,
    'latest_included': False,
    'candidates': [
        {'id': 'cand-1', 'provider': 'codex', 'modified_at': '2026-05-01T00:00:00Z', 'size_bytes': 10, 'latest': False},
    ],
    'has_more': False,
}
_CLEANUP_RESULT = {
    'deleted_count': 1,
    'deleted_bytes': 10,
    'skipped_count': 0,
    'failed_count': 0,
    'unprocessed_count': 0,
    'bytes_note': 'logical_bytes_not_reclaimed_blocks',
    'audit': [],
}


def _context(project_root: Path):
    return SimpleNamespace(project=SimpleNamespace(project_root=project_root))


def _make_project(parent: Path, name: str, *, trusted: bool = True) -> Path:
    root = parent / name
    (root / '.ccb').mkdir(parents=True)
    if trusted:
        ensure_project_identity(root)
    return root


class _RecordingManager:
    """Accepts the policy call shapes and records every call."""

    def __init__(self, name: str, calls: list[tuple[object, ...]]) -> None:
        self.name = name
        self.calls = calls

    def scan(self, **policy):
        self.calls.append((self.name, 'scan', policy))
        return _SCAN_RESULT

    def preview(self, agent: str, retention_days: int, **policy):
        self.calls.append((self.name, 'preview', agent, retention_days, policy))
        return {**_PREVIEW_RESULT, 'preview_id': f'prev-{self.name}'}

    def cleanup(self, preview_id: str, ids: list[str], **confirm):
        self.calls.append((self.name, 'cleanup', preview_id, list(ids), confirm))
        return _CLEANUP_RESULT


def _recording_factory(name: str, calls: list[tuple[object, ...]], created: list[Path]):
    def factory(project_root: Path) -> _RecordingManager:
        created.append(project_root)
        return _RecordingManager(name, calls)

    return factory


def _forbidden_factory(project_root: Path) -> object:
    raise AssertionError(f'no other project may be managed: {project_root}')


def _start_ui(project_root: Path, **kwargs):
    options: dict[str, object] = {
        'idle_timeout_s': 30.0,
        'reload_action': lambda dry_run: {'status': 'ok', 'dry_run': dry_run},
    }
    options.update(kwargs)
    handle = prepare_config_ui(
        _context(project_root),
        ParsedConfigUiCommand(project=None, port=0, no_open=True),
        **options,
    )
    thread = threading.Thread(target=handle.serve_forever, daemon=True)
    thread.start()
    return handle, thread


def _stop_ui(handle, thread: threading.Thread) -> None:
    handle.close()
    thread.join(timeout=3.0)
    assert not thread.is_alive()


def _request(
    base_url: str,
    path: str,
    *,
    method: str = 'GET',
    payload: object | None = None,
    body: bytes | None = None,
    token: str | None = None,
    query: str = '',
) -> tuple[int, bytes]:
    parsed = urlparse(base_url)
    effective_token = parse_qs(parsed.query)['token'][0] if token is None else token
    url = (
        f'{parsed.scheme}://{parsed.netloc}{path}{"&" if "?" in path else "?"}'
        f'{urlencode({"token": effective_token})}{"&" + query if query else ""}'
    )
    data = body if body is not None else (None if payload is None else json.dumps(payload).encode('utf-8'))
    headers = {'Content-Type': 'application/json'} if data is not None else {}
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=5) as response:
            return response.status, response.read()
    except HTTPError as exc:
        with exc:
            return exc.code, exc.read()


def _json(base_url: str, path: str, **kwargs) -> tuple[int, dict[str, object]]:
    status, raw = _request(base_url, path, **kwargs)
    return status, json.loads(raw.decode('utf-8'))


def _post(base_url: str, path: str, payload: object) -> tuple[int, dict[str, object]]:
    return _json(base_url, path, method='POST', payload=payload)


def test_history_projects_grant_other_projects_only_to_an_ephemeral_opted_in_session(
    tmp_path: Path,
    monkeypatch,
) -> None:
    current = _make_project(tmp_path, 'current-repo')
    other = _make_project(tmp_path, 'other-repo')
    only_current = {'projects': [{'key': 'current', 'label': 'current-repo'}], 'excluded_count': 0}

    # Without an opt-in the session owns exactly its own project.
    monkeypatch.delenv('CCB_HISTORY_PROJECTS', raising=False)
    handle, thread = _start_ui(current, token='fixed-token', history_manager_factory=_forbidden_factory)
    try:
        assert _json(handle.url, _PROJECTS) == (200, only_current)
    finally:
        _stop_ui(handle, thread)

    # An opt-in never widens a session whose token was supplied to it.
    unknown = (400, {'status': 'error', 'error': 'project must be a history project key'})
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', str(other))
    handle, thread = _start_ui(current, token='fixed-token', history_manager_factory=_forbidden_factory)
    try:
        assert _json(handle.url, _PROJECTS) == (200, only_current)
        assert _post(handle.url, _SCAN, {'project': 'p1'}) == unknown
        assert _post(handle.url, _SCAN, {'project': str(other)}) == unknown
    finally:
        _stop_ui(handle, thread)

    # Nor one whose token is controlled by project configuration, which project processes can read.
    (current / '.ccb' / 'ccb.config').write_text(
        'version = 2\nentry_window = "main"\n\n[windows]\nmain = "agent1:codex"\n\n'
        '[config_ui]\ntoken_env = "CCB_HISTORY_PROJECTS_TEST_TOKEN"\n',
        encoding='utf-8',
    )
    monkeypatch.setenv('CCB_HISTORY_PROJECTS_TEST_TOKEN', 'stable-secret')
    handle, thread = _start_ui(current, history_manager_factory=_forbidden_factory)
    try:
        assert handle.summary['token_source'] == 'environment'
        assert parse_qs(urlparse(handle.url).query)['token'] == ['stable-secret']
        assert _json(handle.url, _PROJECTS) == (200, only_current)
    finally:
        _stop_ui(handle, thread)


def test_history_projects_catalog_is_deduplicated_bounded_and_path_free(tmp_path: Path, monkeypatch) -> None:
    current = _make_project(tmp_path, 'current-repo')
    other = _make_project(tmp_path, 'other-repo')
    legacy = _make_project(tmp_path, 'legacy-repo', trusted=False)
    alias = tmp_path / 'alias-repo'
    alias.symlink_to(other, target_is_directory=True)
    monkeypatch.setenv(
        'CCB_HISTORY_PROJECTS',
        os.pathsep.join(
            [str(other), '', str(alias), str(current), str(legacy), str(tmp_path / 'missing-repo'), 'relative-repo'],
        ),
    )
    created: list[Path] = []
    calls: list[tuple[object, ...]] = []
    handle, thread = _start_ui(
        current,
        history_manager=_RecordingManager('current', calls),
        history_manager_factory=_recording_factory('other', calls, created),
    )
    try:
        status, catalog = _json(handle.url, _PROJECTS)
        assert status == 200
        assert catalog == {
            'projects': [{'key': 'current', 'label': 'current-repo'}, {'key': 'p1', 'label': 'other-repo'}],
            # alias, the session's own path, the identity-less project, the missing path, the relative path
            'excluded_count': 5,
        }
        rendered = json.dumps(catalog)
        assert str(tmp_path) not in rendered
        assert load_project_identity(other).project_id not in rendered
        assert 'legacy-repo' not in rendered

        # Only catalog keys reach a manager; paths and unknown keys are rejected before any scan.
        unknown = (400, {'status': 'error', 'error': 'project must be a history project key'})
        for path, body in (
            (_SCAN, {'project': 'p2'}),
            (_SCAN, {'project': str(other)}),
            (_PREVIEW, {'project': 'legacy-repo', 'agent': 'worker1', 'retention_days': 14}),
            (_CLEANUP, {'project': 'p1/p2', 'preview_id': 'prev-1', 'ids': ['c1']}),
        ):
            assert _post(handle.url, path, body) == unknown, body
        assert calls == []
        assert created == []

        status, scan = _post(handle.url, _SCAN, {'project': 'p1', **_AGE_POLICY})
        assert (status, scan) == (200, _SCAN_RESULT)
    finally:
        _stop_ui(handle, thread)
    assert created == [other.resolve()]
    assert calls == [('other', 'scan', dict(_AGE_POLICY))]


def test_history_projects_registered_opt_in_reads_the_mobile_host_registry(tmp_path: Path, monkeypatch) -> None:
    current = _make_project(tmp_path, 'current-repo')
    alpha = _make_project(tmp_path / 'one', 'repo')
    beta = _make_project(tmp_path / 'two', 'repo')
    state_dir = tmp_path / 'mobile-state'
    state_dir.mkdir()
    for project in (alpha, beta, current):
        publish_mobile_gateway_project(
            project_id=load_project_identity(project).project_id,
            project_root=project,
            ccbd_socket_path=project / 'ccbd.sock',
            registry_path=state_dir / 'projects.json',
        )
    monkeypatch.setenv('CCB_MOBILE_HOST_STATE_HOME', str(state_dir))
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', 'registered')
    created: list[Path] = []
    calls: list[tuple[object, ...]] = []
    handle, thread = _start_ui(
        current,
        history_manager=_RecordingManager('current', calls),
        history_manager_factory=_recording_factory('registered', calls, created),
    )
    try:
        status, catalog = _json(handle.url, _PROJECTS)
        assert status == 200
        assert {entry['key'] for entry in catalog['projects']} == {'current', 'p1', 'p2'}
        assert sorted(entry['label'] for entry in catalog['projects']) == ['current-repo', 'repo', 'repo (2)']
        assert catalog['excluded_count'] == 0  # The current registration is already included.
        assert str(tmp_path) not in json.dumps(catalog)

        status, scan = _post(handle.url, _SCAN, {'project': 'p1', **_AGE_POLICY})
        assert (status, scan) == (200, _SCAN_RESULT)
    finally:
        _stop_ui(handle, thread)
    assert created in ([alpha.resolve()], [beta.resolve()])
    assert calls == [('registered', 'scan', dict(_AGE_POLICY))]

    # A registry that is missing or empty contributes nothing instead of failing the session.
    monkeypatch.setenv('CCB_MOBILE_HOST_STATE_HOME', str(tmp_path / 'absent-state'))
    handle, thread = _start_ui(current, history_manager_factory=_forbidden_factory)
    try:
        assert _json(handle.url, _PROJECTS) == (
            200,
            {'projects': [{'key': 'current', 'label': 'current-repo'}], 'excluded_count': 0},
        )
    finally:
        _stop_ui(handle, thread)


def test_history_policy_requests_route_to_the_selected_project_manager(tmp_path: Path, monkeypatch) -> None:
    current = _make_project(tmp_path, 'current-repo')
    other = _make_project(tmp_path, 'other-repo')
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', str(other))
    created: list[Path] = []
    calls: list[tuple[object, ...]] = []
    handle, thread = _start_ui(
        current,
        history_manager=_RecordingManager('current', calls),
        history_manager_factory=_recording_factory('other', calls, created),
    )
    try:
        assert _post(handle.url, _SCAN, {'project': 'p1', **_AGE_POLICY}) == (200, _SCAN_RESULT)
        assert _post(handle.url, _SCAN, {'mode': 'count', 'keep_last': 2}) == (200, _SCAN_RESULT)

        count_preview = {'project': 'p1', 'agent': 'worker1', 'mode': 'count', 'retention_days': 0, 'keep_last': 2,
                         'provider': 'codex'}
        assert _post(handle.url, _PREVIEW, count_preview) == (200, {**_PREVIEW_RESULT, 'preview_id': 'prev-other'})
        age_preview = {'agent': 'worker1', 'retention_days': 14, 'mode': 'age'}
        assert _post(handle.url, _PREVIEW, age_preview) == (200, {**_PREVIEW_RESULT, 'preview_id': 'prev-current'})

        clear_all = {'project': 'p1', 'preview_id': 'prev-other', 'ids': ['cand-1'], 'confirm_clear_all': True}
        assert _post(handle.url, _CLEANUP, clear_all) == (200, _CLEANUP_RESULT)
        selective = {'preview_id': 'prev-current', 'ids': ['cand-1'], 'confirm_clear_all': False}
        assert _post(handle.url, _CLEANUP, selective) == (200, _CLEANUP_RESULT)
    finally:
        _stop_ui(handle, thread)
    assert created == [other.resolve()]
    assert calls == [
        ('other', 'scan', dict(_AGE_POLICY)),
        ('current', 'scan', {'mode': 'count', 'retention_days': 0, 'keep_last': 2, 'provider': 'all'}),
        ('other', 'preview', 'worker1', 0, {'mode': 'count', 'keep_last': 2, 'provider': 'codex'}),
        ('current', 'preview', 'worker1', 14, {'mode': 'age', 'keep_last': 1, 'provider': 'all'}),
        ('other', 'cleanup', 'prev-other', ['cand-1'], {'confirm_clear_all': True}),
        ('current', 'cleanup', 'prev-current', ['cand-1'], {'confirm_clear_all': False}),
    ]


def test_history_legacy_single_project_requests_keep_their_call_shapes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv('CCB_HISTORY_PROJECTS', raising=False)
    current = _make_project(tmp_path, 'current-repo')
    calls: list[tuple[object, ...]] = []

    class _LegacyManager:
        """Legacy signatures only: any extra keyword argument would surface as a 500."""

        def scan(self):
            calls.append(('scan',))
            return _SCAN_RESULT

        def preview(self, agent: str, retention_days: int):
            calls.append(('preview', agent, retention_days))
            return _PREVIEW_RESULT

        def cleanup(self, preview_id: str, ids: list[str]):
            calls.append(('cleanup', preview_id, list(ids)))
            return _CLEANUP_RESULT

    handle, thread = _start_ui(current, token='legacy-token', history_manager=_LegacyManager())
    try:
        assert _json(handle.url, '/api/storage/history') == (200, _SCAN_RESULT)
        assert _post(handle.url, _PREVIEW, {'agent': 'worker1', 'retention_days': 30}) == (200, _PREVIEW_RESULT)
        assert _post(handle.url, _CLEANUP, {'preview_id': 'prev-1', 'ids': ['cand-1']}) == (200, _CLEANUP_RESULT)
        assert _post(handle.url, _PREVIEW, {'agent': 'worker1', 'retention_days': 14}) == (
            422,
            {'status': 'error', 'error': 'retention_days must be one of: 7, 30, 90'},
        )
        assert _post(handle.url, _PREVIEW, {'agent': 'worker1'})[0] == 400
        assert _post(handle.url, _CLEANUP, {'preview_id': 'prev-1', 'ids': ['c1'], 'agent': 'worker1'})[0] == 400
    finally:
        _stop_ui(handle, thread)
    assert calls == [('scan',), ('preview', 'worker1', 30), ('cleanup', 'prev-1', ['cand-1'])]


def test_history_policy_requests_reject_invalid_shapes_and_ranges(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv('CCB_HISTORY_PROJECTS', raising=False)
    current = _make_project(tmp_path, 'current-repo')
    calls: list[tuple[object, ...]] = []
    handle, thread = _start_ui(current, token='shape-token', history_manager=_RecordingManager('current', calls))
    unknown_project = 'project must be a history project key'
    integer = 'retention_days must be an integer'
    boolean = 'confirm_clear_all must be a boolean'
    rejected = [
        (_SCAN, b'{"project":"current","project":"current"}', 400, 'duplicate JSON field'),
        (_SCAN, {'project': 'current', 'window': 7}, 400, 'unsupported request field'),
        (_SCAN, {'project': '/tmp'}, 400, unknown_project),
        (_SCAN, {'project': 'p1'}, 400, unknown_project),
        (_SCAN, {'project': None}, 400, unknown_project),
        (_SCAN, {'mode': 'weekly'}, 422, 'invalid_history_mode'),
        (_SCAN, {'mode': 7}, 400, 'mode must be a string'),
        (_SCAN, {'retention_days': 0}, 422, 'invalid_retention_days'),
        (_SCAN, {'retention_days': 3651}, 422, 'invalid_retention_days'),
        (_SCAN, {'retention_days': 14.0}, 400, integer),
        (_SCAN, {'retention_days': True}, 400, integer),
        (_SCAN, {'retention_days': '14'}, 400, integer),
        (_SCAN, {'retention_days': 14, 'keep_last': 0}, 422, 'invalid_keep_last'),
        (_SCAN, {'retention_days': 14, 'keep_last': 1001}, 422, 'invalid_keep_last'),
        (_SCAN, {'mode': 'count', 'retention_days': 7}, 422, 'invalid_retention_days'),
        (_SCAN, {'mode': 'count', 'keep_last': 0}, 422, 'invalid_keep_last'),
        (_SCAN, {'mode': 'clear_all', 'retention_days': 7}, 422, 'invalid_retention_days'),
        (_SCAN, {'mode': 'clear_all', 'keep_last': 1}, 422, 'invalid_keep_last'),
        (_SCAN, {'provider': 'bogus'}, 422, 'invalid_history_provider'),
        (_SCAN, {'provider': None}, 400, 'provider must be a string'),
        (_PREVIEW, {'project': 'current', 'agent': 'all', 'retention_days': 14},
         422, 'a single agent must be selected'),
        (_PREVIEW, {'project': 'current', 'agent': '../escape', 'retention_days': 14}, 422, 'invalid agent name'),
        (_PREVIEW, {'project': 'current', 'agent': 5, 'retention_days': 14}, 400, 'agent must be a non-empty string'),
        (_PREVIEW, {'project': 'current', 'agent': 'worker1', 'paths': ['/etc']}, 400, 'unsupported request field'),
        (_CLEANUP, {'preview_id': 'prev-1', 'ids': ['c1'], 'confirm_clear_all': 'yes'}, 400, boolean),
        (_CLEANUP, {'preview_id': 'prev-1', 'ids': ['c1'], 'confirm_clear_all': 1}, 400, boolean),
        (_CLEANUP, {'project': 'current', 'preview_id': 'prev-1', 'ids': []},
         422, 'at least one candidate id must be selected'),
        (_CLEANUP, {'project': 'current', 'preview_id': 'prev-1', 'ids': ['c1', 'c1']},
         400, 'ids must not contain duplicates'),
    ]
    accepted = [
        (
            {'mode': 'age', 'retention_days': 3650, 'keep_last': 1000, 'provider': 'codex'},
            {'mode': 'age', 'retention_days': 3650, 'keep_last': 1000, 'provider': 'codex'},
        ),
        (
            {'mode': 'count', 'keep_last': 1000},
            {'mode': 'count', 'retention_days': 0, 'keep_last': 1000, 'provider': 'all'},
        ),
        ({'mode': 'clear_all'}, {'mode': 'clear_all', 'retention_days': 0, 'keep_last': 0, 'provider': 'all'}),
        ({'provider': 'omp'}, {'mode': 'age', 'retention_days': 7, 'keep_last': 1, 'provider': 'omp'}),
    ]
    try:
        for path, body, status, error in rejected:
            kwargs: dict[str, object] = {'body': body} if isinstance(body, bytes) else {'payload': body}
            expected = (status, {'status': 'error', 'error': error})
            assert _json(handle.url, path, method='POST', **kwargs) == expected, body
        assert calls == []

        for body, policy in accepted:
            assert _post(handle.url, _SCAN, body) == (200, _SCAN_RESULT)
        assert calls == [('current', 'scan', policy) for _, policy in accepted]
    finally:
        _stop_ui(handle, thread)


def test_history_policy_errors_surface_only_their_codes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv('CCB_HISTORY_PROJECTS', raising=False)
    current = _make_project(tmp_path, 'private-repo')
    failure: dict[str, BaseException] = {}

    class _FailingManager:
        def scan(self, **policy):
            raise failure['scan']

        def preview(self, agent: str, retention_days: int, **policy):
            raise failure['preview']

        def cleanup(self, preview_id: str, ids: list[str], **confirm):
            raise failure['cleanup']

    handle, thread = _start_ui(current, token='error-token', history_manager=_FailingManager())
    cases = [
        (
            _PREVIEW,
            {'project': 'current', 'agent': 'worker1', 'mode': 'clear_all'},
            RuntimeError('history_clear_limit: reduce history with age or count before clearing'),
            409,
            'history_clear_limit',
        ),
        (
            _CLEANUP,
            {'preview_id': 'prev-1', 'ids': ['c1'], 'confirm_clear_all': False},
            ValueError('history_confirmation_mismatch: confirmation must match the previewed mode'),
            422,
            'history_confirmation_mismatch',
        ),
        (
            _CLEANUP,
            {'preview_id': 'prev-1', 'ids': ['c1'], 'confirm_clear_all': True},
            ValueError('history_incomplete_selection: clear all requires the entire verified batch'),
            422,
            'history_incomplete_selection',
        ),
        (
            _PREVIEW,
            {'project': 'current', 'agent': 'worker1', 'provider': 'omp'},
            RuntimeError(f'native_session_unverifiable: {current}/.ccb/secret.jsonl'),
            409,
            'native_session_unverifiable',
        ),
        (
            _CLEANUP,
            {'preview_id': 'prev-1', 'ids': ['c1']},
            RuntimeError(f'unexpected failure under {current}/private'),
            409,
            'history cleanup rejected',
        ),
        (
            _SCAN,
            {'project': 'current'},
            OSError(f'denied reading {current}/.ccb/sessions'),
            500,
            'history scan failed',
        ),
    ]
    try:
        for path, body, exc, status, error in cases:
            failure[path.rsplit('/', 1)[1]] = exc
            result = _post(handle.url, path, body)
            assert result == (status, {'status': 'error', 'error': error}), path
            assert str(current) not in json.dumps(result[1])
    finally:
        _stop_ui(handle, thread)


def test_history_project_requests_reject_a_stale_project_binding(tmp_path: Path, monkeypatch) -> None:
    current = _make_project(tmp_path, 'current-repo')
    other = _make_project(tmp_path, 'other-repo')
    reinit = _make_project(tmp_path, 'reinit-repo')
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', os.pathsep.join([str(other), str(reinit)]))
    created: list[Path] = []
    calls: list[tuple[object, ...]] = []
    handle, thread = _start_ui(
        current,
        history_manager=_RecordingManager('current', calls),
        history_manager_factory=_recording_factory('other', calls, created),
    )
    try:
        # The opted-in project's anchor directory is replaced after the catalog was bound.
        shutil.rmtree(other / '.ccb')
        (other / '.ccb').mkdir()
        for path, body in (
            (_SCAN, {'project': 'p1', **_AGE_POLICY}),
            (_PREVIEW, {'project': 'p1', 'agent': 'worker1', **_AGE_POLICY}),
            (_CLEANUP, {'project': 'p1', 'preview_id': 'prev-1', 'ids': ['c1'], 'confirm_clear_all': True}),
        ):
            assert _post(handle.url, path, body) == (409, _STALE), path

        # Re-initializing identity in place (same root & .ccb inode, new project_id) is also rejected.
        id_path = reinit / '.ccb' / PROJECT_IDENTITY_FILENAME
        id_doc = json.loads(id_path.read_text(encoding='utf-8'))
        id_doc['project_id'] = ('0' if id_doc['project_id'][0] != '0' else '1') + id_doc['project_id'][1:]
        id_path.write_text(json.dumps(id_doc), encoding='utf-8')
        assert _post(handle.url, _SCAN, {'project': 'p2', **_AGE_POLICY}) == (409, _STALE)
        assert created == []

        # The session's own project is held to the same binding.
        current.rename(tmp_path / 'moved-repo')
        current.mkdir()
        (current / '.ccb').mkdir()
        for path, body in (
            (_SCAN, {}),
            (_PREVIEW, {'agent': 'worker1', 'retention_days': 14, 'mode': 'age'}),
            (_CLEANUP, {'preview_id': 'prev-1', 'ids': ['c1'], 'confirm_clear_all': False}),
        ):
            assert _post(handle.url, path, body) == (409, _STALE), path
        assert calls == []

        # The legacy window scan never involved the catalog and keeps its contract.
        assert _json(handle.url, '/api/storage/history') == (200, _SCAN_RESULT)
    finally:
        _stop_ui(handle, thread)
    assert calls == [('current', 'scan', {})]


def test_history_projects_exclude_current_id_conflict_and_runtime_collisions(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import cli.services.history_projects as hp

    current = _make_project(tmp_path, 'current-repo')
    same_id = _make_project(tmp_path, 'same-id-repo')
    first_rt = _make_project(tmp_path, 'rt-one')
    second_rt = _make_project(tmp_path, 'rt-two')

    # Give same_id the same project_id as current while bound to its own root.
    id_path = same_id / '.ccb' / PROJECT_IDENTITY_FILENAME
    id_doc = json.loads(id_path.read_text(encoding='utf-8'))
    id_doc['project_id'] = load_project_identity(current).project_id
    id_path.write_text(json.dumps(id_doc), encoding='utf-8')

    # Simulate two opt-in projects resolving to the same effective runtime directory.
    shared_runtime = (99999, 424242)
    real_runtime_identity = hp._runtime_identity
    first_resolved, second_resolved = first_rt.resolve(), second_rt.resolve()

    def fake_runtime_identity(project):
        if project.project_root in {first_resolved, second_resolved}:
            return shared_runtime
        return real_runtime_identity(project)

    monkeypatch.setattr(hp, '_runtime_identity', fake_runtime_identity)
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', os.pathsep.join([str(same_id), str(first_rt), str(second_rt)]))
    handle, thread = _start_ui(current, history_manager_factory=_forbidden_factory)
    try:
        status, catalog = _json(handle.url, _PROJECTS)
        assert status == 200
        assert catalog == {
            'projects': [{'key': 'current', 'label': 'current-repo'}, {'key': 'p1', 'label': 'rt-one'}],
            # same_id conflicts with current's project_id; second_rt shares first_rt's runtime directory.
            'excluded_count': 2,
        }
    finally:
        _stop_ui(handle, thread)


def test_history_project_routes_share_auth_and_the_history_lock(tmp_path: Path, monkeypatch) -> None:
    current = _make_project(tmp_path, 'current-repo')
    other = _make_project(tmp_path, 'other-repo')
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', str(other))
    entered = threading.Event()
    release = threading.Event()
    calls: list[tuple[object, ...]] = []

    class _BlockingManager(_RecordingManager):
        def scan(self, **policy):
            entered.set()
            assert release.wait(timeout=3.0)
            return super().scan(**policy)

    handle, thread = _start_ui(
        current,
        history_manager=_RecordingManager('current', calls),
        history_manager_factory=lambda project_root: _BlockingManager('other', calls),
    )
    scan_body = {'project': 'p1', **_AGE_POLICY}
    preview_body = {'project': 'p1', 'agent': 'worker1', **_AGE_POLICY}
    cleanup_body = {'project': 'p1', 'preview_id': 'prev-1', 'ids': ['c1'], 'confirm_clear_all': True}
    routes = (
        ('GET', _PROJECTS, {}),
        ('POST', _SCAN, {'payload': scan_body}),
        ('POST', _PREVIEW, {'payload': preview_body}),
        ('POST', _CLEANUP, {'payload': cleanup_body}),
    )
    try:
        for method, path, kwargs in routes:
            assert _request(handle.url, path, method=method, token='wrong-token', **kwargs)[0] == 403, path
            assert _request(handle.url, path, method=method, query='project=/etc', **kwargs)[0] == 400, path
        assert _request(handle.url, _SCAN)[0] == 404
        assert _request(handle.url, _PROJECTS, method='POST', payload={})[0] == 404
        assert calls == []

        # An in-flight scan of another project holds the same history lock as every legacy route.
        first: list[tuple[int, dict[str, object]]] = []
        worker = threading.Thread(target=lambda: first.append(_post(handle.url, _SCAN, scan_body)))
        worker.start()
        assert entered.wait(timeout=2.0)
        assert _json(handle.url, '/api/storage/history') == (409, _BUSY)
        assert _post(handle.url, _SCAN, {}) == (409, _BUSY)
        assert _post(handle.url, _PREVIEW, preview_body) == (409, _BUSY)
        assert _post(handle.url, _CLEANUP, cleanup_body) == (409, _BUSY)
        assert _json(handle.url, _PROJECTS)[0] == 200
        release.set()
        worker.join(timeout=3.0)
        assert first == [(200, _SCAN_RESULT)]
    finally:
        release.set()
        _stop_ui(handle, thread)
    assert calls == [('other', 'scan', dict(_AGE_POLICY))]


def test_same_agent_clear_is_bound_to_one_project_and_needs_confirmation(tmp_path: Path, monkeypatch) -> None:
    from datetime import datetime, timezone
    from test_agent_history_cleanup import build_trusted_codex_history_fixture

    current, other = tmp_path / 'current', tmp_path / 'other'
    now = datetime.now(timezone.utc)
    local, remote = [build_trusted_codex_history_fixture(root, now=now) for root in (current, other)]
    monkeypatch.setenv('CCB_HISTORY_PROJECTS', str(other))
    handle, thread = _start_ui(current)
    try:
        status, catalog = _json(handle.url, _PROJECTS)
        assert status == 200
        target = next(row['key'] for row in catalog['projects'] if row['label'] == 'other')
        policy = {'project': target, 'agent': 'agent1', 'mode': 'clear_all', 'retention_days': 0,
                  'keep_last': 0, 'provider': 'codex'}
        for confirmed in (False, True):
            status, review = _post(handle.url, _PREVIEW, policy)
            assert status == 200 and review['latest_included'] and review['retained_count'] == 1
            selection = {'preview_id': review['preview_id'], 'ids': [item['id'] for item in review['candidates']],
                         'confirm_clear_all': confirmed}
            assert _post(handle.url, _CLEANUP, {'project': 'current', **selection})[0] != 200
            status, result = _post(handle.url, _CLEANUP, {'project': target, **selection})
            if not confirmed:
                assert status != 200 and result['error'] == 'history_confirmation_mismatch'
                assert remote['recent'].exists() and remote['old_primary'].exists()
            else:
                assert status == 200 and result['deleted_count'] == 2
        assert remote['bound'].exists() and not remote['recent'].exists() and not remote['old_primary'].exists()
        assert all(local[name].exists() for name in ('bound', 'recent', 'old_primary'))
    finally:
        _stop_ui(handle, thread)
