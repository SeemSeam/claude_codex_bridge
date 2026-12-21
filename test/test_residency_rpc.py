"""``project_residency`` on the daemon: a strict shape, the project's own Agents only, the panel contract on the wire."""
from __future__ import annotations

from contextlib import contextmanager
import sys
import threading
from types import SimpleNamespace as NS

import pytest

from ccbd.app import CcbdApp
from ccbd.handlers import build_project_residency_handler
from ccbd.handlers.project_residency import MAX_PANEL_AGENTS
from ccbd.services.lifecycle import build_lifecycle
from ccbd.socket_client import CcbdClient, CcbdClientError
from ccbd.socket_server_runtime.loop import serve_forever
from test_ccbd_residency import _attach, _dispatcher

NOW = '2026-05-29T00:00:00Z'
ROW = {'name': 'coder', 'provider': 'pi', 'mode': 'auto', 'state': 'resident'}
REFUSED = {'status': 'blocked', 'reason': 'invalid_request', 'agents': []}
# Rows of the served project: the implicit default hands ``coder`` to a worker where workers exist
# (Linux tmux) and leaves it an ordinary pane elsewhere; ``helper`` is pinned to one by an explicit always.
WORKERS = sys.platform == 'linux'
CODER = {'name': 'coder', 'provider': 'codex', 'mode': 'auto' if WORKERS else 'always',
         'state': 'unknown' if WORKERS else 'always'}
HELPER = {'name': 'helper', 'provider': 'claude', 'mode': 'always', 'state': 'always'}

# Nothing but ``{action: status}`` and ``{action: sleep|wake, agent: name}``: another action, a
# field that would pick a project, a path, an id or a second Agent, or a name that is not one.
MALFORMED = [
    None, [], 'status', {}, {'action': None}, {'action': ['status']}, {'action': b'status'},
    {'action': 'Status'}, {'action': ' status '}, {'action': ''}, {'action': 'restart'},
    {'action': 'status', 'agent': 'coder'}, {'action': 'status', 'agent': None},
    {'action': 'status', 'project_id': 'p'}, {'action': 'status', 'project_root': '/elsewhere'},
    {'action': 'status', 'path': '/elsewhere'}, {'action': 'status', 'id': 'x'},
    {'action': 'status', 'target': 'all'},
    {'action': 'sleep'}, {'action': 'wake'},
    {'action': 'sleep', 'agent': None}, {'action': 'sleep', 'agent': ''}, {'action': 'sleep', 'agent': ' '},
    {'action': 'sleep', 'agent': 7}, {'action': 'sleep', 'agent': ['coder']},
    {'action': 'sleep', 'agent': {'name': 'coder'}},
    {'action': 'sleep', 'agent': '../coder'}, {'action': 'sleep', 'agent': '/tmp/ccbd.sock'},
    {'action': 'sleep', 'agent': 'all'}, {'action': 'sleep', 'agent': 'user'},
    {'action': 'sleep', 'agent': 'c' * 33},
    {'action': 'sleep', 'agent': 'coder', 'project_id': 'p'},
    {'action': 'sleep', 'agent': 'coder', 'path': '/elsewhere'},
    {'action': 'sleep', 'agent': 'coder', 'agent_name': 'helper'},
    {'action': 'sleep', 'agent': 'coder', 'force': True},
]


class Panel:
    """A scripted residency coordinator: every call is recorded and answered per the contract."""

    def __init__(self, answer: dict | None = None) -> None:
        self.answer = answer if answer is not None else {'status': 'ok', 'agents': [ROW]}
        self.calls: list[tuple[str, str | None]] = []

    def panel(self, action, agent=None) -> dict:
        self.calls.append((action, agent))
        return self.answer


# --- the handler and the coordinator -------------------------------------------------------


def test_a_well_formed_request_reaches_the_coordinator_and_its_answer_is_the_payload() -> None:
    panel = Panel()
    handle = build_project_residency_handler(NS(_residency=panel))

    assert handle({'action': 'status'}) == {'status': 'ok', 'agents': [ROW]}
    panel.answer = {'status': 'accepted', 'agents': [dict(ROW, pending='sleep')]}
    assert handle({'action': 'sleep', 'agent': ' Coder '}) == panel.answer
    assert panel.calls == [('status', None), ('sleep', 'coder')]


@pytest.mark.parametrize('payload', MALFORMED)
def test_anything_but_the_two_shapes_is_refused_before_the_coordinator(payload) -> None:
    panel = Panel()
    handle = build_project_residency_handler(NS(_residency=panel))

    assert handle(payload) == REFUSED
    assert panel.calls == []


@pytest.mark.parametrize('status', ['ok', 'accepted', 'blocked'])
def test_an_answer_never_carries_more_rows_than_the_config_control_reads(status: str) -> None:
    rows = [dict(ROW, name=f'agent{i}') for i in range(MAX_PANEL_AGENTS + 1)]
    panel = Panel({'status': status, 'agents': rows})
    handle = build_project_residency_handler(NS(_residency=panel))

    answer = handle({'action': 'status'})

    assert answer == {'status': status, 'agents': rows[:MAX_PANEL_AGENTS]}
    assert len(panel.answer['agents']) == MAX_PANEL_AGENTS + 1  # the coordinator's own answer is left alone


def test_the_projects_own_refusals_are_the_coordinators(tmp_path) -> None:
    d, _ctx = _dispatcher(tmp_path / 'repo', 'codex', 'claude')
    _coordinator, executor = _attach(d)
    handle = build_project_residency_handler(d)

    assert handle({'action': 'status'}) == {'status': 'ok', 'agents': [
        {'name': 'codex', 'provider': 'codex', 'mode': 'always', 'state': 'always'},
        {'name': 'claude', 'provider': 'claude', 'mode': 'always', 'state': 'always'},
    ]}
    for action in ('sleep', 'wake'):
        unknown = handle({'action': action, 'agent': 'nobody'})
        assert (unknown['status'], unknown['reason']) == ('blocked', 'unknown_agent')
        ordinary = handle({'action': action, 'agent': 'codex'})
        assert (ordinary['status'], ordinary['reason']) == ('blocked', 'not_worker')
    assert executor.submissions == []


def test_an_accepted_manual_action_is_pending_and_a_replay_is_refused_busy(tmp_path) -> None:
    d, _ctx = _dispatcher(tmp_path / 'repo', 'claude')
    coordinator, executor = _attach(d)
    # A worker the policy handed this Agent's residency to; what it would do is the coordinator's concern.
    coordinator._workers['claude'] = NS(summary={'residency_state': 'resident'})
    handle = build_project_residency_handler(d)
    pending = [dict(name='claude', provider='claude', mode='always', state='resident', pending='sleep')]

    answer = handle({'action': 'sleep', 'agent': 'claude'})

    assert answer == {'status': 'accepted', 'agents': pending}
    assert executor.submissions == [('claude', 0.0)]
    replay = handle({'action': 'sleep', 'agent': 'claude'})
    assert replay == {'status': 'blocked', 'reason': 'busy', 'agents': pending}
    assert executor.submissions == [('claude', 0.0)]


# --- the registered op on the daemon's socket ----------------------------------------------


def _app(tmp_path) -> CcbdApp:
    root = tmp_path / 'repo'
    (root / '.ccb').mkdir(parents=True)
    (root / '.ccb' / 'ccb.config').write_text(
        'version = 2\nentry_window = "main"\n\n[windows]\nmain = "coder:codex, helper:claude"\n'
        '\n[ui.sidebar]\nmode = "every_window"\nwidth = "15%"\nbottom_height = 20\n'
        '\n[agents.helper.env]\nCCB_RESIDENCY = "always"\n',
        encoding='utf-8',
    )
    return CcbdApp(root, clock=lambda: NOW, pid=4242)


@contextmanager
def _serving(app: CcbdApp):
    """The daemon's socket serving requests, with nothing else the daemon does on a tick."""
    app.socket_server.listen()
    thread = threading.Thread(
        target=serve_forever, args=(app.socket_server,), kwargs={'poll_interval': 0.05}, daemon=True)
    thread.start()
    try:
        yield CcbdClient(app.paths.ccbd_socket_path)
    finally:
        app.socket_server.request_shutdown()
        thread.join(timeout=5)


def test_the_config_controls_call_answers_the_panel_contract(tmp_path) -> None:
    with _serving(_app(tmp_path)) as client:
        call = client.with_timeout(10).request

        status = call('project_residency', {'action': 'status'})

        rows = {row['name']: row for row in status.pop('agents')}
        assert status == {'status': 'ok'}
        assert rows == {'coder': CODER, 'helper': HELPER}
        # Only the ordinary Agent and an unconfigured name are addressed: an accepted manual action on the
        # worker-backed one would run against a real pane. Its refusal and acceptance are the handler tests above.
        assert call('project_residency', {'action': 'wake', 'agent': 'helper', 'project_root': '/elsewhere'}) == REFUSED
        for action in ('sleep', 'wake'):
            ordinary = call('project_residency', {'action': action, 'agent': 'helper'})
            assert (ordinary['status'], ordinary['reason']) == ('blocked', 'not_worker')
            assert ordinary['agents'] == list(rows.values())
            unknown = call('project_residency', {'action': action, 'agent': 'nobody'})
            assert (unknown['status'], unknown['reason']) == ('blocked', 'unknown_agent')
        assert set(unknown) == {'status', 'reason', 'agents'}


def test_no_residency_request_is_served_while_the_daemon_is_stopping(tmp_path, monkeypatch) -> None:
    app = _app(tmp_path)
    consulted: list[tuple[str, str | None]] = []
    monkeypatch.setattr(
        app.dispatcher._residency, 'panel',
        lambda action, agent=None: consulted.append((action, agent)) or {'status': 'ok', 'agents': []},
    )
    app.lifecycle_store.save(build_lifecycle(
        project_id=app.project_id,
        occurred_at=NOW,
        desired_state='stopped',
        phase='stopping',
        generation=1,
        keeper_pid=app.keeper_pid,
        owner_pid=app.pid,
        owner_daemon_instance_id=app.daemon_instance_id,
        config_signature=str(app.config_identity.get('config_signature') or '') or None,
        socket_path=app.paths.ccbd_socket_path,
        shutdown_intent='kill',
    ))

    with _serving(app) as client:
        for request in ({'action': 'status'}, {'action': 'sleep', 'agent': 'coder'}):
            with pytest.raises(CcbdClientError, match='lifecycle_stopping'):
                client.with_timeout(10).request('project_residency', request)

    assert consulted == []
