"""A mailbox-only residency worker pane takes no typed input from CCB Mobile.

The worker in such a pane never reads its terminal, so keys sent to it are
accepted by tmux and dropped. The gateway must refuse them and point at the
agent's mailbox instead, while the pane stays readable and ordinary panes keep
taking input. The gateway learns what a pane holds from the session sidecar the
launch wrote, so each worker state is represented by that sidecar alone: a
resident, hibernated or cold worker keeps the signature its launch wrote.
"""
from __future__ import annotations

import base64
import json
import socket
import threading
from pathlib import Path

import pytest

import mobile_gateway.terminal as terminal_module
import mobile_gateway.service as service_module
from mobile_gateway import MobileGatewayService, build_mobile_gateway_server, parse_listen_address
from test_mobile_gateway_service import (
    _FakeCcbdClient,
    _service,
    _wait_for,
    _websocket_connect,
    _websocket_read_json,
    _websocket_read_until,
    _websocket_send_json,
)

_SIGNATURE = 'f' * 64
_WORKER_KEYS = {'ccb_worker_signature': _SIGNATURE, 'ccb_worker_socket': '/tmp/ccb-worker.sock'}
_WORKER_SIDECARS = {
    'resident': {**_WORKER_KEYS, 'ccb_worker_mode': 'auto'},
    'hibernated': {**_WORKER_KEYS, 'ccb_worker_mode': 'auto'},
    'ondemand-cold': {**_WORKER_KEYS, 'ccb_worker_mode': 'ondemand'},
    'legacy-omp': {'omp_worker_signature': _SIGNATURE, 'omp_worker_mode': 'auto'},
}
_BODY = 'continue with the next step'
_AGENT_TARGET = {'kind': 'agent', 'agent': 'mobile', 'window': 'main'}
_WINDOW_TARGET = {'kind': 'window_active_pane', 'window': 'main'}


class _OmpCcbdClient(_FakeCcbdClient):
    def project_view(self, *, schema_version: int = 1) -> dict[str, object]:
        payload = super().project_view(schema_version=schema_version)
        payload['view']['agents'][0]['provider'] = 'omp'
        return payload


class _UntouchedCollab:
    """Stands in for the OMP Collab client; a worker must be refused before it is used."""

    def __getattr__(self, name: str):
        raise AssertionError(f'OMP Collab {name} was used for a worker pane')


def _write_sidecar(root: Path, provider: str, agent: str = 'mobile', **fields: object) -> Path:
    path = root / '.ccb' / f'.{provider}-{agent}-session'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({'provider': provider, 'agent_name': agent, 'pane_id': '%2', 'active': True, **fields}),
        encoding='utf-8',
    )
    return path


def _claim(service, *scopes: str) -> dict[str, str]:
    pairing = service.create_pairing_payload(gateway_url='http://127.0.0.1:8787', scopes=scopes)
    _, claim = service.dispatch_post('/v1/pairing/claim', {'pairing_code': str(pairing['pairing_code'])})
    return {'Authorization': f'Bearer {claim["device_token"]}'}


def _message_service(root: Path, mobile_dir: Path, fake: _FakeCcbdClient, sent: list[tuple[object, str]]):
    return _service(
        fake,
        project_root=root,
        mobile_dir=mobile_dir,
        terminal_message_sender=lambda target, text: sent.append((target, text)) or {},
    )


def _submit(service, headers: dict[str, str]) -> tuple[int, dict[str, object]]:
    return service.dispatch_post(
        '/v1/projects/proj-demo/agents/mobile/messages',
        {
            'project_id': 'proj-demo',
            'agent': 'mobile',
            'namespace_epoch': 4,
            'idempotency_key': 'mobile-msg-1',
            'body': _BODY,
        },
        headers,
    )


def _recording_tmux(calls: list[list[str]]):
    """Record every tmux invocation and answer like a pane that shows a prompt.

    Like ``subprocess.run``, stdout is text only for a caller that asked for text.
    """

    def run(command, **kwargs):
        call = list(command)
        calls.append(call)
        if 'display-message' in call:
            output = '0\n' if '#{history_size}' in call else '@0\t113\t30\t100\t30\tlayout-token'
        else:
            output = 'prompt$ ' if 'capture-pane' in call else ''
        return type('Completed', (), {
            'returncode': 0,
            'stdout': output if kwargs.get('text') else output.encode('ascii'),
            'stderr': '' if kwargs.get('text') else b'',
        })()

    return run


def _read_open_ack(sock: socket.socket) -> dict[str, object]:
    """The open acknowledgement; an error frame names itself instead of reading past it."""
    while True:
        frame = _websocket_read_json(sock)
        if frame.get('type') == 'open':
            return frame
        assert frame.get('type') != 'error', frame


def _terminal_records(mobile_dir: Path) -> list[dict[str, object]]:
    text = (mobile_dir / 'terminal-tokens.jsonl').read_text(encoding='utf-8')
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _stream_terminal(service, handle: dict[str, object], script) -> None:
    server = build_mobile_gateway_server(parse_listen_address('127.0.0.1:0'), service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    sock: socket.socket | None = None
    try:
        thread.start()
        host, port = server.server_address[:2]
        sock = _websocket_connect(host, port, f'/v1/terminals/{handle["terminal_id"]}')
        _websocket_send_json(
            sock,
            {'type': 'open', 'terminal_id': handle['terminal_id'], 'token': handle['terminal_token']},
        )
        script(sock)
    finally:
        if sock is not None:
            sock.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _open_terminal(service: MobileGatewayService, headers: dict[str, str], target: dict[str, object]) -> dict[str, object]:
    _, handle = service.dispatch_post(
        '/v1/projects/proj-demo/terminals',
        {'project_id': 'proj-demo', 'namespace_epoch': 4, 'target': target},
        headers,
    )
    return handle


@pytest.mark.parametrize('state', tuple(_WORKER_SIDECARS))
def test_message_submit_to_worker_is_refused_with_a_mailbox_only_error(tmp_path: Path, state: str) -> None:
    root = tmp_path / 'repo'
    root.mkdir()
    provider = 'omp' if state == 'legacy-omp' else 'codex'
    _write_sidecar(root, provider, **_WORKER_SIDECARS[state])
    fake = _OmpCcbdClient() if state == 'legacy-omp' else _FakeCcbdClient()
    sent: list[tuple[object, str]] = []
    service = _message_service(root, tmp_path / 'mobile', fake, sent)
    service._omp_collab = _UntouchedCollab()

    status, payload = _submit(service, _claim(service, 'view', 'message_submit'))

    assert status == 409
    assert payload['status'] == 'blocked'
    assert payload['agent'] == 'mobile'
    blocked = payload['terminal_blocked']
    assert blocked['code'] == 'input_mailbox_only_use_ask'
    assert blocked['capability_status'] == 'blocked'
    assert blocked['degraded_next_action'] == 'send_via_ask'
    assert 'Agent mobile' in blocked['message']
    assert 'nothing was sent' in blocked['message']
    assert 'ask' in blocked['message']
    assert sent == []
    assert not any(call[0] == 'submit' for call in fake.calls)
    assert 'ccb-worker.sock' not in json.dumps(payload)


@pytest.mark.parametrize(
    ('sidecars', 'provider'),
    [
        pytest.param((), 'codex', id='never-launched'),
        pytest.param((('mobile', {'ccb_residency_reason': 'provider_unverified'}),), 'codex', id='ordinary-fallback'),
        pytest.param((('mobile', None),), 'codex', id='unreadable-sidecar'),
        pytest.param((('other', _WORKER_SIDECARS['resident']),), 'codex', id='another-agent-is-the-worker'),
        pytest.param((), 'unlisted-provider', id='provider-without-session-file-name'),
    ],
)
def test_message_submit_reaches_an_ordinary_pane(
    tmp_path: Path,
    sidecars: tuple[tuple[str, dict[str, object] | None], ...],
    provider: str,
) -> None:
    root = tmp_path / 'repo'
    root.mkdir()
    for agent, fields in sidecars:
        path = _write_sidecar(root, provider, agent=agent, **(fields or {}))
        if fields is None:
            path.write_text('{not json', encoding='utf-8')

    class _Client(_FakeCcbdClient):
        def project_view(self, *, schema_version: int = 1) -> dict[str, object]:
            payload = super().project_view(schema_version=schema_version)
            payload['view']['agents'][0]['provider'] = provider
            return payload

    sent: list[tuple[object, str]] = []
    service = _message_service(root, tmp_path / 'mobile', _Client(), sent)

    status, payload = _submit(service, _claim(service, 'view', 'message_submit'))

    assert status == 202
    assert payload['message_submit']['state'] == 'sent'
    assert [text for _, text in sent] == [_BODY]


@pytest.mark.parametrize('target', [_AGENT_TARGET, _WINDOW_TARGET], ids=['agent-pane', 'window-active-pane'])
def test_worker_terminal_streams_output_but_refuses_raw_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: dict[str, object],
) -> None:
    root = tmp_path / 'repo'
    root.mkdir()
    _write_sidecar(root, 'codex', **_WORKER_SIDECARS['resident'])
    mobile_dir = tmp_path / 'mobile'
    tmux_calls: list[list[str]] = []
    monkeypatch.setattr(terminal_module, 'resolve_tmux_binary', lambda socket_path, session_name: 'tmux')
    monkeypatch.setattr(terminal_module.subprocess, 'run', _recording_tmux(tmux_calls))
    service = _service(
        _FakeCcbdClient(),
        project_root=root,
        mobile_dir=mobile_dir,
        terminal_session_factory=terminal_module.TmuxTerminalSession,
    )
    handle = _open_terminal(service, _claim(service, 'view', 'terminal_input'), target)

    def script(sock: socket.socket) -> None:
        open_ack = _read_open_ack(sock)
        assert open_ack['input_supported'] is False
        assert 'ask' in open_ack['input_blocked_reason']
        _websocket_read_until(sock, 'output')
        assert any('capture-pane' in call for call in tmux_calls)

        _websocket_send_json(
            sock,
            {'type': 'input', 'seq': 1, 'bytes_b64': base64.b64encode(b'ls\r').decode('ascii')},
        )
        refused = _websocket_read_until(sock, 'error')
        assert refused['code'] == 'input_mailbox_only_use_ask'
        assert 'nothing was sent' in refused['message']
        _websocket_send_json(sock, {'type': 'paste', 'seq': 2, 'text': 'hello'})
        assert _websocket_read_until(sock, 'error')['code'] == 'input_mailbox_only_use_ask'

        # The refusal keeps the stream open, so the pane can still be watched.
        _websocket_send_json(sock, {'type': 'unknown-frame'})
        assert _websocket_read_until(sock, 'error')['code'] == 'unsupported_terminal_frame'
        assert not any('send-keys' in call for call in tmux_calls)
        assert _terminal_records(mobile_dir)[-1]['last_input_seq'] == 0
        assert 'terminal_input_accepted' not in (mobile_dir / 'audit.jsonl').read_text(encoding='utf-8')

    _stream_terminal(service, handle, script)


@pytest.mark.parametrize(
    ('target', 'active_pane_id', 'worker_elsewhere'),
    [
        pytest.param(_AGENT_TARGET, None, False, id='agent-pane-without-worker'),
        pytest.param(_WINDOW_TARGET, '%9', True, id='pane-no-agent-owns-beside-a-worker'),
    ],
)
def test_ordinary_terminal_keeps_taking_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: dict[str, object],
    active_pane_id: str | None,
    worker_elsewhere: bool,
) -> None:
    root = tmp_path / 'repo'
    root.mkdir()
    if worker_elsewhere:
        _write_sidecar(root, 'codex', **_WORKER_SIDECARS['resident'])

    class _Client(_FakeCcbdClient):
        def project_view(self, *, schema_version: int = 1) -> dict[str, object]:
            payload = super().project_view(schema_version=schema_version)
            if active_pane_id is not None:
                payload['view']['windows'][0]['active_pane_id'] = active_pane_id
            return payload

    mobile_dir = tmp_path / 'mobile'
    tmux_calls: list[list[str]] = []
    monkeypatch.setattr(terminal_module, 'resolve_tmux_binary', lambda socket_path, session_name: 'tmux')
    monkeypatch.setattr(terminal_module.subprocess, 'run', _recording_tmux(tmux_calls))
    service = _service(
        _Client(),
        project_root=root,
        mobile_dir=mobile_dir,
        terminal_session_factory=terminal_module.TmuxTerminalSession,
    )
    handle = _open_terminal(service, _claim(service, 'view', 'terminal_input'), target)
    expected = ['tmux', '-S', '/tmp/ccb-demo/tmux.sock', 'send-keys', '-t', active_pane_id or '%2', '-l', 'a']

    def script(sock: socket.socket) -> None:
        open_ack = _read_open_ack(sock)
        assert open_ack['input_supported'] is True
        assert 'input_blocked_reason' not in open_ack

        _websocket_send_json(sock, {'type': 'input', 'seq': 1, 'bytes_b64': base64.b64encode(b'a').decode('ascii')})
        _wait_for(lambda: expected in tmux_calls)
        assert _terminal_records(mobile_dir)[-1]['last_input_seq'] == 1

    _stream_terminal(service, handle, script)


def test_worker_pane_stays_readable_through_terminal_open_and_history(tmp_path: Path) -> None:
    root = tmp_path / 'repo'
    root.mkdir()
    _write_sidecar(root, 'codex', **_WORKER_SIDECARS['ondemand-cold'])
    histories: list[object] = []
    service = _service(
        _FakeCcbdClient(),
        project_root=root,
        mobile_dir=tmp_path / 'mobile',
        terminal_history_factory=lambda target: histories.append(target) or {'blocks': [{'text': 'idle'}]},
    )
    headers = _claim(service, 'view', 'terminal_input')

    assert _open_terminal(service, headers, _AGENT_TARGET).get('terminal_token')
    status, payload = service.dispatch_get(
        '/v1/projects/proj-demo/terminal-history?agent=mobile&namespace_epoch=4',
        headers,
    )

    assert status == 200
    assert payload['status'] == 'ok'
    assert payload['terminal_history']['blocks'] == [{'text': 'idle'}]
    assert [target.agent for target in histories] == ['mobile']


def test_worker_whose_state_was_relocated_is_still_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / 'repo'
    root.mkdir()
    relocated = tmp_path / 'relocated-state'
    relocated.mkdir()
    (relocated / '.codex-mobile-session').write_text(
        json.dumps({'provider': 'codex', 'agent_name': 'mobile', 'pane_id': '%2', **_WORKER_SIDECARS['resident']}),
        encoding='utf-8',
    )

    class _RelocatedLayout:
        ccb_dir = root / '.ccb'
        runtime_state_root = relocated

    monkeypatch.setattr(service_module, 'PathLayout', lambda project_root: _RelocatedLayout())
    sent: list[tuple[object, str]] = []
    service = _message_service(root, tmp_path / 'mobile', _FakeCcbdClient(), sent)

    status, payload = _submit(service, _claim(service, 'view', 'message_submit'))

    assert status == 409
    assert payload['terminal_blocked']['code'] == 'input_mailbox_only_use_ask'
    assert sent == []
    target = service._terminal_attach_target(
        {
            'terminal_id': 'term-relocated',
            'project_id': 'proj-demo',
            'target_epoch': 4,
            'target_summary': {'project_id': 'proj-demo', 'agent': 'mobile', 'window': 'main'},
            'geometry': {},
        },
        include_history=True,
    )
    assert target.input_supported is False
    assert 'ask' in target.blocked_reason
