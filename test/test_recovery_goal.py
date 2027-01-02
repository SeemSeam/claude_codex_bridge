import json
import os
import shlex
import time
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace as NS

import pytest
from provider_backends.residency import local_editor, recovery_goal as goal, wake_receipt
from provider_backends.residency.native_pane import NativeConflict

SID = '0199abcd-1111-4ccc-8ddd-444455556666'


def test_exact_resume_only():
    invocation = 'exec ' + shlex.join(['codex', '-c', 'tui.terminal_title=["session-id"]', 'resume', SID])
    command = 'unset X; ' + invocation
    result = goal.disable_goals(command, invocation, SID)
    assert result == command.replace(' resume ', ' -c features.goals=false resume ')
    for bad in (invocation + '; exit', invocation + ' prompt', invocation.replace('resume', '--disable goals resume')):
        with pytest.raises(NativeConflict):
            goal.disable_goals('unset X; ' + bad, bad, SID)


def test_optional_grant_does_not_gate_a_normal_release(tmp_path, monkeypatch):
    tmp_path.chmod(0o755)
    monkeypatch.setattr(goal, 'RELEASE_ROOT', tmp_path)
    assert goal.claim(None, None, relay=None) is None
    assert not goal.pending(None)

    goal.manifest_path().touch(mode=0o600)
    with pytest.raises(NativeConflict, match='candidate_root_untrusted'):
        goal.claim(None, None, relay=None)
    with pytest.raises(NativeConflict, match='candidate_root_untrusted'):
        goal.pending(None)
    assert goal.manifest_path().is_file()


def test_exclusive_grant(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    monkeypatch.setattr(goal, 'RELEASE_ROOT', tmp_path)
    pid, ticks = goal.identity(os.getpid())
    pane = NS(runtime=NS(provider='codex', agent_name='agent1', project_id='a'*64, pane_id='%2', tmux_socket_path='/tmp/socket'),
              launch={'ccb_session_id': 'launch', 'codex_resume_id': SID})
    cp = dict(session_id=SID, revision='b'*64)
    data = dict(schema=1, nonce='c'*32, candidate_root=str(tmp_path), daemon_pid=pid, daemon_ticks=ticks,
                relay_pid=pid, relay_ticks=ticks, project_id='a'*64, agent='agent1', launch='launch', pane='%2',
                socket='/tmp/socket', boot_id=wake_receipt.boot_id(), expiry_boottime=time.clock_gettime(time.CLOCK_BOOTTIME)+60, **cp)
    def issue():
        goal.manifest_path().write_text(json.dumps(data))
        goal.manifest_path().chmod(0o600)
    def consume():
        return goal.claim(pane, cp, relay=lambda: [pid, ticks])
    issue()
    pane.runtime.agent_name = 'other'
    assert consume() is None
    pane.runtime.agent_name = 'agent1'
    assert consume() == data
    assert consume() is None
    issue()
    with pytest.raises(NativeConflict):
        consume()


# --- the wake nobody asked for by name ----------------------------------------------------------------


CP = dict(session_id=SID, revision='b' * 64)


def _gated_pane(monkeypatch, *, agent='agent1'):
    """A barrier-capable Codex pane on a parked relay with the barrier, its gated wake recorded instead of run."""
    invocation = 'exec ' + shlex.join(['codex', 'resume', SID])
    pane = local_editor.LocalEditorPane.__new__(local_editor.LocalEditorPane)
    pane.runtime = NS(agent_name=agent, provider='codex', project_id='a' * 64, pane_id='%2', tmux_socket_path='/tmp/socket')
    pane.launch = {'ccb_session_id': 'launch', 'codex_resume_id': SID, 'codex_native_invocation': invocation,
                   'codex_native_app_server': False}
    pane.uses_pane_terminal = True
    pane.checkpoint = lambda checkpoint: checkpoint
    pane._native_command = lambda checkpoint: invocation
    pane.prepare_respawn = lambda: None
    pane.terminal_status = lambda: {'phase': 'parked', 'barrier': wake_receipt.BARRIER}
    gated = []
    pane._gated_wake = lambda command, persist, relay=None: gated.append((command, relay))

    @contextmanager
    def connection():
        yield object()

    pane._terminal_connection = connection
    monkeypatch.setattr(local_editor.transport, 'peer', lambda conn: os.getpid())
    return pane, gated, invocation


def _candidate_root(tmp_path, monkeypatch):
    root = tmp_path / 'candidate'
    root.mkdir()
    root.chmod(0o700)
    monkeypatch.setattr(goal, 'RELEASE_ROOT', root)
    return root


def _issue(root, pane):
    """One grant addressed to this daemon and pane, pinned to the relay that is this very process here."""
    pid, ticks = goal.identity(os.getpid())
    data = dict(schema=1, nonce='c' * 32, candidate_root=str(root), daemon_pid=pid, daemon_ticks=ticks,
                relay_pid=pid, relay_ticks=ticks, project_id=pane.runtime.project_id, agent=pane.runtime.agent_name,
                launch='launch', pane='%2', socket='/tmp/socket', boot_id=wake_receipt.boot_id(),
                expiry_boottime=time.clock_gettime(time.CLOCK_BOOTTIME) + 60, **CP)
    goal.manifest_path().write_text(json.dumps(data))
    goal.manifest_path().chmod(0o600)
    return data


def test_a_wake_nobody_asked_for_never_spends_the_grant(tmp_path, monkeypatch):
    root = _candidate_root(tmp_path, monkeypatch)
    pane, gated, invocation = _gated_pane(monkeypatch)
    persisted = []
    grant = _issue(root, pane)
    assert goal.pending(pane) is True and goal.manifest_path().read_text() == json.dumps(grant)  # a read spends nothing

    with pytest.raises(NativeConflict, match='recovery_grant_pending'):
        with goal.withheld():
            pane.wake_terminal(CP, persist=persisted.append)

    assert goal.manifest_path().read_text() == json.dumps(grant)  # left whole for the wake it names
    assert not goal.spent_path(grant['nonce']).exists() and persisted == [] and gated == []
    # The wake a person asked for spends it as before, and that wake alone resumes with goals disabled.
    pane.wake_terminal(CP, persist=persisted.append)
    assert not goal.manifest_path().exists() and goal.spent_path(grant['nonce']).exists()
    assert gated == [(invocation.replace(' resume ', ' -c features.goals=false resume '),
                      [os.getpid(), grant['daemon_ticks']])]


def test_a_wake_nobody_asked_for_proceeds_where_no_grant_is_addressed(tmp_path, monkeypatch):
    root = _candidate_root(tmp_path, monkeypatch)
    pane, gated, invocation = _gated_pane(monkeypatch)
    assert goal.pending(pane) is False
    grant = _issue(root, pane)
    other, other_gated, _ = _gated_pane(monkeypatch, agent='other')
    assert goal.pending(other) is False  # a manifest that is not this pane's is nobody's here

    with goal.withheld():
        other.wake_terminal(CP, persist=lambda receipt: None)
        with pytest.raises(NativeConflict, match='recovery_grant_pending'):
            pane.wake_terminal(CP, persist=lambda receipt: None)  # the grant names this very pane

    assert other_gated == [(invocation, None)] and gated == []
    assert goal.manifest_path().read_text() == json.dumps(grant)


def test_the_foreground_open_of_a_native_pane_runs_its_wake_inside_that_scope(monkeypatch):
    from ccbd.services.dispatcher_runtime.residency_runtime import interactive

    slot = interactive.InteractiveSlot.__new__(interactive.InteractiveSlot)
    seen = []
    slot.wake = interactive.WakeOpening()
    slot._transition = nullcontext
    slot._activate = lambda: seen.append(goal.withheld_here())
    slot.activate(None)
    slot.activate(None, restore_only=True)

    assert seen == [False, True]
    assert goal.withheld_here() is False  # the scope ends with the wake it scoped
