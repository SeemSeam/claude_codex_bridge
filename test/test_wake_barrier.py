"""Gated native wake: a provider runs only after ccbd durably recorded its ownership."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import threading
from time import monotonic, sleep
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from ccbd.services.dispatcher_runtime.residency_runtime import interactive
from ccbd.services.dispatcher_runtime.residency_runtime.workers import Blocked, NativeBusy
from provider_backends.residency import local_editor, pane_terminal, wake_receipt
from provider_backends.residency.native_pane import NativeConflict
from storage.atomic import atomic_write_json
from terminal_runtime.retained_frame import read_record

pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='the wake barrier is Linux /proc only')
BARRIER, PREPARE, COMMIT = wake_receipt.BARRIER, wake_receipt.PREPARE, wake_receipt.COMMIT
CHECKPOINT = dict(session_id='session', session_path='/x/rollout.jsonl', revision='abc')
SAVED = dict(binding={}, ancestry=[], checkpoint=CHECKPOINT, phase='hibernated', terminal_pid=5, sleep_pane_pid=5,
             runtime_instance_id='old', frame={'rows': 1})
DEADLINE = 5
LEADER = '''
import os, subprocess, sys
print(os.getpid(), open('/proc/self/stat', 'rb').read().rsplit(b')', 1)[1].split()[19].decode(), flush=True)
member = subprocess.Popen([sys.executable, '-c', sys.argv[2]], start_new_session=False, stdin=subprocess.DEVNULL,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
open(sys.argv[1], 'w').write(str(member.pid))
'''
MEMBER = 'import time; time.sleep(60)'
ESCAPED_MEMBER = 'import os, time; os.setpgid(0, 0); time.sleep(60)'
SLEEPER = [sys.executable, '-c', 'import time; time.sleep(60)']


class _Terminal:
    """Keeps the pty master open exactly like the relay's real terminal."""

    def __init__(self, *, fail_attach=False):
        self.master = None
        self.fail_attach = fail_attach
        self.detached = False
        self.input_epoch = self.input_quiet = 0
        self.pending = self.frame_ready = False
        self.child_title = None

    def attach(self, master):
        if self.fail_attach:
            raise OSError('terminal attach failed')
        self.master = master

    def detach(self, *, preserve_draft=False):
        self.detached = True
        self.close()

    def publish(self):
        pass

    def drain_exit(self):
        pass

    def close(self):
        if self.master is not None:
            os.close(self.master)
            self.master = None


def _relay(monkeypatch, gates, *, fail_attach=False):
    monkeypatch.setattr(os, 'get_terminal_size', lambda *_: os.terminal_size((80, 24)))

    class Recording(pane_terminal.WakeGate):
        def __init__(self):
            super().__init__()
            gates.append(self)

    monkeypatch.setattr(pane_terminal, 'WakeGate', Recording)
    relay = pane_terminal.PaneTerminal.__new__(pane_terminal.PaneTerminal)
    relay.options = NS(actor='alpha', launch='launch', frontend=None)
    relay.terminal = _Terminal(fail_attach=fail_attach)
    relay.child = relay.generation = relay.editor_digest = None
    relay.phase = 'parked'
    return relay


class _Daemon:
    """The daemon's end of one relay connection; the relay serves it in a thread."""

    def __init__(self, relay, request=None):
        self.server, self.client = socket.socketpair()
        self.client.settimeout(DEADLINE)
        self.error = None
        self.thread = threading.Thread(target=self._serve, args=(relay, request), daemon=True)
        self.thread.start()
        if request is not None:
            self.reply = pane_terminal.transport.receive(self.client)

    def _serve(self, relay, request):
        try:
            if request is None:
                relay.handle(self.server)
            else:
                relay.prepare_wake(self.server, request)
        except (OSError, ValueError) as exc:  # the relay loop handles these the same way
            self.error = exc
        finally:
            self.server.close()

    def commit(self, token):
        pane_terminal.transport.send(self.client, dict(operation=COMMIT, actor='alpha', launch='launch', token=token))
        return pane_terminal.transport.receive(self.client)

    def close(self):
        self.client.close()
        self.thread.join(DEADLINE)
        assert not self.thread.is_alive(), 'the relay never finished serving the connection'


def _marker(tmp_path):
    return tmp_path / 'provider-ran'


def _command(marker):
    return f'echo ran > {shlex.quote(str(marker))}'


def _blocked_in_gate(pid):
    """The child sleeps in its pipe read; a broken gate would exec and exit instead."""
    deadline = monotonic() + DEADLINE
    while monotonic() < deadline:
        try:
            status = Path(f'/proc/{pid}/status').read_text()
            wchan = Path(f'/proc/{pid}/wchan').read_text().strip()
        except OSError:
            return False
        if 'State:\tS' in status and ('pipe' in wchan or wchan in {'0', ''}):
            return True
        sleep(.02)
    return False


def _spawns(marker):
    deadline = monotonic() + DEADLINE
    while monotonic() < deadline and not marker.exists():
        sleep(.02)
    return marker.exists()


def _dead_pid():
    child = subprocess.Popen([sys.executable, '-c', 'pass'])
    child.wait()
    return child.pid


def _kill(pid):
    try:
        os.kill(pid, 9)
    except ProcessLookupError:
        return
    deadline = monotonic() + DEADLINE
    while monotonic() < deadline and Path(f'/proc/{pid}').exists():
        sleep(.02)


def _leader_with_member(tmp_path, script):
    """A session leader that already exited, leaving ``script`` alive in its session."""
    members = tmp_path / 'member'
    leader = subprocess.run([sys.executable, '-c', LEADER, str(members), script], start_new_session=True,
                            capture_output=True, text=True, timeout=DEADLINE, check=True)
    pid, start = map(int, leader.stdout.split())
    return pid, start, int(members.read_text())


def test_gated_child_execs_the_provider_only_after_the_relay_releases_it(tmp_path, monkeypatch):
    gates, marker = [], _marker(tmp_path)
    relay, gate = _relay(monkeypatch, gates), pane_terminal.WakeGate()
    try:
        relay.start(_command(marker), gate=gate)
        child = relay.child
        assert _blocked_in_gate(child.pid) and not marker.exists()
        start = int(wake_receipt.fields(child.pid)[19])
        assert gate.identity() == [child.pid, start, child.pid]
        gate.release()
        assert child.wait(timeout=DEADLINE) == 0
        assert marker.exists()
    finally:
        gate._close()
        relay.close()


def test_gated_child_exits_without_exec_when_the_relay_is_lost(tmp_path, monkeypatch):
    marker = _marker(tmp_path)
    relay, gate = _relay(monkeypatch, []), pane_terminal.WakeGate()
    try:
        relay.start(_command(marker), gate=gate)
        child = relay.child
        assert _blocked_in_gate(child.pid)
        # Losing the relay closes its write end: the child reads EOF.
        os.close(gate._write_fd)
        gate._write_fd = None
        assert child.wait(timeout=DEADLINE) == 125
        assert not marker.exists()
    finally:
        gate._close()
        relay.close()


def test_prepare_wake_aborts_the_child_when_the_daemon_disconnects_before_commit(tmp_path, monkeypatch):
    gates, marker = [], _marker(tmp_path)
    relay = _relay(monkeypatch, gates)
    daemon = _Daemon(relay, dict(token='a' * 32, command=_command(marker)))
    try:
        assert daemon.reply['barrier'] == BARRIER and daemon.reply['token'] == 'a' * 32
        assert daemon.reply['relay'] == wake_receipt.relay_identity(os.getpid())
        assert daemon.reply['child'] == gates[0].identity()
        assert _blocked_in_gate(daemon.reply['child'][0]) and not marker.exists()
        daemon.client.close()
    finally:
        daemon.close()
        relay.close()
    assert gates[0].child.wait(timeout=DEADLINE) == -9
    assert not marker.exists()
    assert relay.phase == 'wake_failed' and relay.child is None and relay.terminal.detached


def test_prepare_wake_aborts_the_child_on_a_commit_for_another_token(tmp_path, monkeypatch):
    gates, marker = [], _marker(tmp_path)
    relay = _relay(monkeypatch, gates)
    daemon = _Daemon(relay, dict(token='a' * 32, command=_command(marker)))
    try:
        assert daemon.commit('b' * 32) == {'error': 'wake_not_committed'}
    finally:
        daemon.close()
        relay.close()
    assert gates[0].child.wait(timeout=DEADLINE) == -9
    assert not marker.exists()
    assert relay.phase == 'wake_failed'


def test_prepare_wake_releases_the_child_only_after_the_matching_commit(tmp_path, monkeypatch):
    gates, marker = [], _marker(tmp_path)
    relay = _relay(monkeypatch, gates)
    daemon = _Daemon(relay, dict(token='a' * 32, command=_command(marker)))
    try:
        assert _blocked_in_gate(daemon.reply['child'][0]) and not marker.exists()
        assert daemon.commit('a' * 32) == dict(phase='waking', barrier=BARRIER, token='a' * 32, committed=True)
        assert _spawns(marker)
        assert relay.phase == 'waking' and relay.child is gates[0].child
    finally:
        daemon.close()
        relay.close()


def _recording_popen(monkeypatch, spawned):
    real = subprocess.Popen

    def popen(*args, **kwargs):
        spawned.append(real(*args, **kwargs))
        return spawned[-1]

    monkeypatch.setattr(subprocess, 'Popen', popen)


def test_start_failure_after_spawn_kills_the_child_and_leaves_the_relay_parked(monkeypatch):
    spawned = []
    _recording_popen(monkeypatch, spawned)
    relay, gate = _relay(monkeypatch, [], fail_attach=True), pane_terminal.WakeGate()
    with pytest.raises(OSError, match='attach failed'):
        relay.start('echo ran', gate=gate)
    assert spawned[0].wait(timeout=DEADLINE) == -9
    assert relay.child is None and relay.phase == 'parked'
    with pytest.raises(OSError, match='attach failed'):
        relay.start('echo ran')
    assert spawned[1].wait(timeout=DEADLINE) == -9
    assert relay.child is None and relay.phase == 'parked'


def _serving_relay(monkeypatch, gates, tmp_path):
    """A parked relay serving one real connection in a thread, authenticated by a lease naming this process."""
    relay = _relay(monkeypatch, gates)
    atomic_write_json(tmp_path / 'lease.json', dict(ccbd_pid=os.getpid(), generation=1, project_id='project',
                                                    mount_state='mounted'))
    relay.options = NS(actor='alpha', launch='launch', frontend=None, project='project',
                       lease=str(tmp_path / 'lease.json'))
    return relay, _Daemon(relay)


def test_legacy_wake_whose_start_fails_leaves_the_relay_parked(tmp_path, monkeypatch):
    spawned = []
    _recording_popen(monkeypatch, spawned)
    relay, daemon = _serving_relay(monkeypatch, [], tmp_path)
    relay.terminal.fail_attach = True
    monkeypatch.setattr(pane_terminal.transport, 'receive', lambda conn, limit=0: dict(
        operation='wake', actor='alpha', launch='launch', command='echo ran'))
    try:
        daemon.close()
        assert str(daemon.error) == 'terminal attach failed'
        assert spawned[0].wait(timeout=DEADLINE) == -9
    finally:
        relay.close()
    assert relay.child is None and relay.phase == 'parked'


def _live_pane(daemon, marker):
    """A real ``LocalEditorPane`` whose terminal connection is the relay's socket."""
    pane = local_editor.LocalEditorPane.__new__(local_editor.LocalEditorPane)
    pane.runtime, pane.launch = NS(agent_name='alpha', provider='codex'), {'ccb_session_id': 'launch'}
    pane.uses_pane_terminal = True
    pane.checkpoint = lambda checkpoint: checkpoint
    pane._native_command = lambda checkpoint: _command(marker)
    pane.prepare_respawn = lambda: None
    pane.terminal_status = lambda: {'phase': 'parked', 'barrier': BARRIER}

    @contextmanager
    def connection():
        yield daemon.client

    pane._terminal_connection = connection
    return pane


def test_provider_runs_only_after_the_durable_child_receipt(tmp_path, monkeypatch):
    gates, marker = [], _marker(tmp_path)
    relay, daemon = _serving_relay(monkeypatch, gates, tmp_path)
    pane = _live_pane(daemon, marker)
    slot = _slot(tmp_path)
    saved = dict(_saved(pane_pid=os.getpid()), phase='hibernated')
    persist, observed = slot._persist_wake_receipt(saved), []

    def durable(receipt):
        persist(receipt)
        if receipt is not None and receipt['child'] is not None:
            observed.append((read_record(slot.path)['wake_receipt']['child'], marker.exists()))

    try:
        pane.wake_terminal(CHECKPOINT, persist=durable)
        child = wake_receipt.child_identity(gates[0].child.pid)
        assert observed == [(child, False)]  # the receipt is durable while the provider has not run yet
        assert _spawns(marker)
        record = read_record(slot.path)
        assert record['phase'] == 'waking'
        assert record['wake_receipt'] == dict(barrier=BARRIER, token=record['wake_receipt']['token'],
                                              boot_id=wake_receipt.boot_id(),
                                              relay=wake_receipt.relay_identity(os.getpid()), child=child)
    finally:
        daemon.close()
        relay.close()


def test_lost_commit_ack_keeps_the_durable_child_receipt_for_the_normal_observer(tmp_path, monkeypatch):
    gates, marker = [], _marker(tmp_path)
    relay, daemon = _serving_relay(monkeypatch, gates, tmp_path)
    pane = _live_pane(daemon, marker)
    slot = _slot(tmp_path)
    saved = dict(_saved(pane_pid=os.getpid()), phase='hibernated')
    receive = pane._terminal_receive

    def lost_ack(conn):
        answer = receive(conn)
        if answer.get('committed'):
            raise OSError('connection reset after the commit')
        return answer

    pane._terminal_receive = lost_ack
    try:
        with pytest.raises(OSError, match='connection reset'):
            pane.wake_terminal(CHECKPOINT, persist=slot._persist_wake_receipt(saved))
        assert _spawns(marker)  # the provider did start: only the acknowledgement was lost
        record = read_record(slot.path)
        assert record['phase'] == 'waking'
        assert record['wake_receipt']['child'][0] == gates[0].child.pid
        assert gates[0].child.wait(timeout=DEADLINE) == 0  # the released provider ran to completion
        # The waking observer continues from the receipt instead of rolling back or re-waking.
        slot._require_waking_terminal(NS(terminal_status=lambda: {'phase': 'waking'}), record, os.getpid())
        assert read_record(slot.path) == record
    finally:
        daemon.close()
        relay.close()


def _pane(monkeypatch, *, barrier=True, child=None, relay_pid=None, status_error=None):
    """A binding whose terminal transport is a recording fake."""
    pane = local_editor.LocalEditorPane.__new__(local_editor.LocalEditorPane)
    pane.runtime = NS(agent_name='alpha', provider='codex')
    pane.launch = {'ccb_session_id': 'launch', 'codex_native_app_server': False}
    pane.uses_pane_terminal = True
    pane.checkpoint = lambda checkpoint: checkpoint
    pane._native_command = lambda checkpoint: 'codex resume'
    events, sent, relay = [], [], relay_pid or os.getpid()
    pane.prepare_respawn = lambda: events.append('prepare_respawn')

    def status():
        events.append('status')
        if status_error:
            raise status_error
        return {'phase': 'parked', 'barrier': BARRIER} if barrier else {'phase': 'parked'}

    pane.terminal_status = status

    @contextmanager
    def connection():
        events.append('connect')
        try:
            yield object()
        finally:
            events.append('close')

    pane._terminal_connection = connection
    monkeypatch.setattr(local_editor.transport, 'peer', lambda conn: relay)
    monkeypatch.setattr(local_editor.transport, 'send',
                        lambda conn, data: (events.append(data['operation']), sent.append(data)))

    def receive(conn, limit=0):
        last = sent[-1]
        if last['operation'] == 'wake':
            return {'phase': 'waking'}
        if last['operation'] == COMMIT:
            return {'phase': 'waking', 'committed': True}
        return dict(phase='waking', barrier=BARRIER, token=last['token'], generation='gen',
                    relay=wake_receipt.relay_identity(relay), child=child())
    monkeypatch.setattr(local_editor.transport, 'receive', receive)
    return pane, events


def _slot(tmp_path):
    slot = interactive.InteractiveSlot.__new__(interactive.InteractiveSlot)
    slot.path = tmp_path / 'interactive-hibernation.json'
    slot.now = monotonic
    slot._fast_probe_until = 0
    slot.summary = {}
    slot.name = 'one'
    slot.wake = interactive.WakeOpening()
    slot.owner = NS(_opening_over=lambda *args: None)
    slot._guard = lambda: None
    return slot


def _recording_persist(slot, saved, events):
    """The daemon's real durable callback, recording what it was asked to persist."""
    persist = slot._persist_wake_receipt(saved)

    def durable(receipt):
        events.append('persist:legacy' if receipt is None else
                      'persist:intent' if receipt['child'] is None else 'persist:child')
        persist(receipt)
    return durable


def test_gated_wake_commits_only_after_the_child_receipt_is_durable(tmp_path, monkeypatch):
    child = subprocess.Popen(SLEEPER, start_new_session=True)
    try:
        pane, events = _pane(monkeypatch, child=lambda: wake_receipt.child_identity(child.pid))
        slot = _slot(tmp_path)
        persist, writes = _recording_persist(slot, SAVED, events), []

        def durable(receipt):
            persist(receipt)
            writes.append(read_record(slot.path)['wake_receipt'])

        pane.wake_terminal(CHECKPOINT, persist=durable)
        assert events == ['status', 'connect', 'persist:intent', 'prepare_respawn', PREPARE, 'persist:child',
                          COMMIT, 'close']
        assert [item['child'] for item in writes] == [None, wake_receipt.child_identity(child.pid)]
        assert all(item['boot_id'] == wake_receipt.boot_id()
                   and item['relay'] == wake_receipt.relay_identity(os.getpid()) for item in writes)
    finally:
        child.kill()
        child.wait()


def test_gated_wake_never_commits_when_the_child_receipt_cannot_be_persisted(tmp_path, monkeypatch):
    child = subprocess.Popen(SLEEPER, start_new_session=True)
    try:
        pane, events = _pane(monkeypatch, child=lambda: wake_receipt.child_identity(child.pid))
        slot = _slot(tmp_path)
        persist = slot._persist_wake_receipt(SAVED)

        def failing(receipt):
            events.append('persist:intent' if receipt['child'] is None else 'persist:child')
            if receipt['child'] is not None:
                raise OSError('disk full')
            persist(receipt)

        with pytest.raises(OSError, match='disk full'):
            pane.wake_terminal(CHECKPOINT, persist=failing)
        assert events == ['status', 'connect', 'persist:intent', 'prepare_respawn', PREPARE, 'persist:child', 'close']
        assert read_record(slot.path)['wake_receipt']['child'] is None
    finally:
        child.kill()
        child.wait()


def test_gated_wake_refuses_a_reply_naming_a_child_the_relay_did_not_spawn(tmp_path, monkeypatch):
    child = subprocess.Popen(SLEEPER, start_new_session=True)
    try:
        pane, events = _pane(monkeypatch, child=lambda: wake_receipt.child_identity(child.pid),
                             relay_pid=os.getppid())
        with pytest.raises(NativeConflict) as refused:
            pane.wake_terminal(CHECKPOINT, persist=lambda receipt: events.append('persist'))
        assert refused.value.reason == 'wake_child_unknown'
        assert COMMIT not in events and events[-1] == 'close'
    finally:
        child.kill()
        child.wait()


def test_wake_terminal_writes_nothing_before_the_relay_answered(tmp_path, monkeypatch):
    pane, events = _pane(monkeypatch, status_error=OSError('relay unavailable'))
    slot = _slot(tmp_path)
    with pytest.raises(OSError, match='relay unavailable'):
        pane.wake_terminal(CHECKPOINT, persist=slot._persist_wake_receipt(SAVED))
    assert events == ['status'] and not slot.path.exists()


def test_wake_terminal_keeps_the_legacy_wake_when_the_relay_has_no_barrier(tmp_path, monkeypatch):
    legacy = ['prepare_respawn', 'connect', 'wake', 'close']
    pane, events = _pane(monkeypatch, barrier=False)
    slot = _slot(tmp_path)
    saved = dict(_saved(pane_pid=os.getpid()), phase='hibernated')
    # The unversioned waking record is durable before the unrecorded provider can start.
    pane.wake_terminal(CHECKPOINT, persist=_recording_persist(slot, saved, events))
    assert events == ['status', 'persist:legacy', *legacy]
    record = read_record(slot.path)
    assert record['phase'] == 'waking' and 'wake_receipt' not in record
    pane, events = _pane(monkeypatch)
    pane.wake_terminal(CHECKPOINT)
    assert events == legacy


@pytest.mark.parametrize('provider,terminal,server,expected', [
    ('codex', True, False, True), ('codex', True, True, False), ('codex', False, False, False),
    ('claude', True, False, False),
])
def test_only_a_terminal_backed_codex_without_a_managed_app_server_is_admitted(provider, terminal, server, expected):
    pane = local_editor.LocalEditorPane.__new__(local_editor.LocalEditorPane)
    pane.runtime, pane.uses_pane_terminal = NS(provider=provider), terminal
    pane.launch = {'codex_native_app_server': server}
    assert pane.wake_barrier is expected


def _receipt(*, relay=None, child=None, boot=None, token=None):
    return dict(barrier=BARRIER, token=token or 'a' * 32, boot_id=boot or wake_receipt.boot_id(),
                relay=list(relay if relay is not None else [_dead_pid(), 1]), child=child)


def _saved(receipt=None, *, ancestry=None, pane_pid=None):
    """A waking record; a sealed one names the same pid for the relay and the sleeping renderer."""
    relay = receipt.get('relay') if isinstance(receipt, dict) else None
    if pane_pid is None:
        pane_pid = relay[0] if isinstance(relay, list) and relay else _dead_pid()
    saved = dict(phase='waking', binding={}, checkpoint=CHECKPOINT, frame={'rows': 1}, runtime_instance_id='old',
                 ancestry=ancestry if ancestry is not None else [[_dead_pid(), 1]],
                 terminal_pid=pane_pid, sleep_pane_pid=pane_pid)
    if receipt is not None:
        saved['wake_receipt'] = receipt
    return saved


def test_verify_abandoned_wake_refuses_while_the_child_is_alive():
    child = subprocess.Popen(SLEEPER, start_new_session=True)
    try:
        saved = _saved(_receipt(child=wake_receipt.child_identity(child.pid)))
        with pytest.raises(NativeConflict) as refused:
            wake_receipt.verify_abandoned_wake(saved)
        assert refused.value.reason == 'wake_child_alive'
        assert saved['wake_receipt']['child'] is not None  # the caller normalizes its own copy
    finally:
        child.kill()
        child.wait()


@pytest.mark.parametrize('member_script', [MEMBER, ESCAPED_MEMBER])
def test_verify_abandoned_wake_refuses_a_surviving_group_or_session_member(tmp_path, member_script):
    pid, start, member = _leader_with_member(tmp_path, member_script)
    try:
        with pytest.raises(NativeConflict) as refused:
            wake_receipt.verify_abandoned_wake(_saved(_receipt(child=[pid, start, pid])))
        assert refused.value.reason == 'wake_group_alive'
    finally:
        _kill(member)


def test_verify_wake_child_gone_checks_the_child_and_not_the_relay():
    child = subprocess.Popen(SLEEPER, start_new_session=True)
    try:
        live_relay = _saved(_receipt(relay=wake_receipt.relay_identity(os.getpid()),
                                     child=wake_receipt.child_identity(child.pid)), pane_pid=os.getpid())
        with pytest.raises(NativeConflict) as refused:
            wake_receipt.verify_wake_child_gone(live_relay)
        assert refused.value.reason == 'wake_child_alive'
        child.kill()
        child.wait()
        assert wake_receipt.verify_wake_child_gone(live_relay) == live_relay['wake_receipt']
        with pytest.raises(NativeConflict) as refused:
            wake_receipt.verify_abandoned_wake(live_relay)
        assert refused.value.reason == 'relay_alive'
    finally:
        child.kill()
        child.wait()


def test_verify_abandoned_wake_fails_closed_on_unknown_process_visibility(monkeypatch):
    real_open = open

    def unreadable(path, *args, **kwargs):
        if str(path) == f'/proc/{os.getpid()}/stat':
            raise PermissionError('hidden')
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(wake_receipt, 'open', unreadable, raising=False)
    with pytest.raises(NativeConflict) as refused:
        dead = _dead_pid()
        wake_receipt.verify_abandoned_wake(_saved(_receipt(child=[dead, 1, dead])))
    assert refused.value.reason == 'process_unknown'


def test_verify_abandoned_wake_refuses_changed_boot_live_relay_and_mismatched_identity():
    with pytest.raises(NativeConflict) as refused:
        wake_receipt.verify_abandoned_wake(_saved(_receipt(boot=str(uuid4()))))
    assert refused.value.reason == 'boot_changed'
    with pytest.raises(NativeConflict) as refused:
        wake_receipt.verify_abandoned_wake(_saved(_receipt(relay=wake_receipt.relay_identity(os.getpid())),
                                                 pane_pid=os.getpid()))
    assert refused.value.reason == 'relay_alive'
    with pytest.raises(NativeConflict) as refused:
        wake_receipt.verify_abandoned_wake(_saved(_receipt(), ancestry=[wake_receipt.relay_identity(os.getpid())]))
    assert refused.value.reason == 'ancestry_alive'
    for mismatch in (dict(terminal_pid=_dead_pid()), dict(sleep_pane_pid=_dead_pid()), dict(phase='hibernated')):
        with pytest.raises(NativeConflict) as refused:
            wake_receipt.verify_abandoned_wake({**_saved(_receipt()), **mismatch})
        assert refused.value.reason == 'receipt_conflict'


def test_verify_abandoned_wake_accepts_only_a_complete_proof():
    childless = _receipt()
    assert wake_receipt.verify_abandoned_wake(_saved(childless)) == childless
    dead = _dead_pid()
    proven = _receipt(child=[dead, 1, dead])
    assert wake_receipt.verify_abandoned_wake(_saved(proven)) == proven
    complete = _receipt()
    for invalid in ({}, {k: v for k, v in complete.items() if k != 'token'},
                    {k: v for k, v in complete.items() if k != 'child'},
                    dict(complete, relay=[True, 1], child=[dead, 1, dead]), dict(complete, child=[dead, 1, dead + 1]),
                    dict(complete, child=[dead, 1]), dict(complete, child=[0, 1, 0])):
        with pytest.raises(NativeConflict) as refused:
            wake_receipt.verify_abandoned_wake(_saved(invalid))
        assert refused.value.reason == 'wake_receipt_invalid'
    with pytest.raises(NativeConflict) as refused:
        wake_receipt.verify_abandoned_wake(_saved(None))
    assert refused.value.reason == 'wake_receipt_missing'


def test_rollback_to_hibernated_strips_the_receipt_in_every_path(tmp_path):
    slot, receipt = _slot(tmp_path), _receipt()
    saved = _saved(receipt)
    pid = saved['terminal_pid']
    parked = NS(checkpoint=lambda checkpoint: checkpoint, terminal_status=lambda: {'phase': 'parked'})
    with pytest.raises(Blocked) as refused:
        slot._require_waking_terminal(parked, saved, pid)
    assert str(refused.value) == 'wake_failed'
    assert read_record(slot.path)['phase'] == 'hibernated' and 'wake_receipt' not in read_record(slot.path)
    failed = NS(checkpoint=lambda checkpoint: checkpoint, terminal_status=lambda: {'phase': 'wake_failed'},
                terminal_call=lambda operation: {'phase': 'parked'})
    slot.path.unlink()
    with pytest.raises(Blocked):
        slot._require_waking_terminal(failed, saved, pid)
    assert 'wake_receipt' not in read_record(slot.path)
    slot.path.unlink()
    restored = NS(uses_pane_terminal=True, checkpoint=lambda checkpoint: checkpoint,
                  restart_command=lambda checkpoint: 'cmd', started_with=lambda command: True,
                  paint_frame=lambda path: None, wait_for_frame=lambda path: 7)
    with pytest.raises(Blocked):
        slot._restore_failed_wake(restored, saved, _dead_pid())
    rolled_back = read_record(slot.path)
    assert rolled_back['phase'] == 'hibernated' and rolled_back['sleep_pane_pid'] == 7
    assert 'wake_receipt' not in rolled_back


def test_live_relay_rollback_keeps_the_receipt_while_the_relays_child_survives(tmp_path):
    child = subprocess.Popen(SLEEPER, start_new_session=True)
    try:
        saved = _saved(_receipt(child=wake_receipt.child_identity(child.pid)))
        slot = _slot(tmp_path)
        atomic_write_json(slot.path, saved)
        calls = []
        binding = NS(checkpoint=lambda checkpoint: checkpoint, terminal_status=lambda: {'phase': 'wake_failed'},
                     terminal_call=lambda operation: calls.append(operation) or {'phase': 'parked'})
        with pytest.raises(Blocked) as refused:
            slot._require_waking_terminal(binding, saved, saved['terminal_pid'])
        assert str(refused.value) == 'wake_child_alive' and calls == []
        assert read_record(slot.path) == saved
        child.kill()
        child.wait()
        with pytest.raises(Blocked) as refused:
            slot._require_waking_terminal(binding, saved, saved['terminal_pid'])
        assert str(refused.value) == 'wake_failed' and calls == ['repaint']
        assert 'wake_receipt' not in read_record(slot.path)
    finally:
        child.kill()
        child.wait()


def test_restore_over_a_dead_pane_needs_the_full_proof_before_any_repaint(tmp_path):
    child = subprocess.Popen(SLEEPER, start_new_session=True)
    slot, calls = _slot(tmp_path), []
    binding = NS(uses_pane_terminal=True, checkpoint=lambda checkpoint: checkpoint,
                 restart_command=lambda checkpoint: 'cmd', started_with=lambda command: True,
                 paint_frame=lambda path: calls.append('paint'), wait_for_frame=lambda path: 7,
                 frame_pane=lambda path: pytest.fail('unexpected frame check'))
    try:
        saved = _saved(_receipt(child=wake_receipt.child_identity(child.pid)))
        atomic_write_json(slot.path, saved)
        with pytest.raises(Blocked) as refused:
            slot._restore_failed_wake(binding, saved, _dead_pid())
        assert str(refused.value) == 'wake_child_alive' and calls == []
        assert read_record(slot.path) == saved
    finally:
        child.kill()
        child.wait()
    with pytest.raises(Blocked) as refused:
        slot._restore_failed_wake(binding, saved, _dead_pid())
    assert str(refused.value) == 'wake_failed' and calls == ['paint']
    assert 'wake_receipt' not in read_record(slot.path)
    pid, start, member = _leader_with_member(tmp_path, MEMBER)
    try:
        orphan = _saved(_receipt(child=[pid, start, pid]))
        atomic_write_json(slot.path, orphan)
        with pytest.raises(Blocked) as refused:
            slot._restore_failed_wake(binding, orphan, _dead_pid())
        assert str(refused.value) == 'wake_group_alive' and calls == ['paint']
        assert read_record(slot.path) == orphan
    finally:
        _kill(member)


@pytest.mark.parametrize('eligible', [True, False])
def test_activate_writes_the_waking_record_only_through_the_persist_callback(tmp_path, eligible):
    slot = _slot(tmp_path)
    slot.d, slot.name = NS(_chain_transition_lock=nullcontext()), 'alpha'
    saved = dict(_saved(None, ancestry=[[_dead_pid(), 1]]), phase='hibernated')
    atomic_write_json(slot.path, saved)
    calls = []
    binding = NS(uses_pane_terminal=True, pane=lambda: (saved['terminal_pid'], False, None, False),
                 wake_barrier=eligible, terminal_status=lambda: {'phase': 'parked'},
                 checkpoint=lambda checkpoint: checkpoint,
                 wake_terminal=lambda checkpoint, persist=None: calls.append(persist),
                 respawn=lambda checkpoint: pytest.fail('a parked relay is woken through its own connection'))
    slot._binding, slot._load = lambda: binding, lambda _binding: saved
    with pytest.raises(NativeBusy):
        slot._activate()
    record = read_record(slot.path)
    if not eligible:
        assert calls == [None] and record['phase'] == 'waking' and 'wake_receipt' not in record
        return
    assert len(calls) == 1 and calls[0] is not None
    assert record == saved  # no waking record exists before the durable callback writes one
    calls[0](None)  # a relay without the barrier gets its unversioned waking record first
    assert read_record(slot.path)['phase'] == 'waking' and 'wake_receipt' not in read_record(slot.path)
    calls[0](_receipt(relay=[saved['terminal_pid'], 1], child=[7, 1, 7]))
    assert read_record(slot.path)['wake_receipt']['child'] == [7, 1, 7]


def test_activate_over_a_dead_pane_needs_the_full_proof_before_any_respawn(tmp_path):
    child = subprocess.Popen(SLEEPER, start_new_session=True)
    try:
        saved = _saved(_receipt(child=wake_receipt.child_identity(child.pid)))
        slot = _slot(tmp_path)
        atomic_write_json(slot.path, saved)
        binding = NS(uses_pane_terminal=True, pane=lambda: (saved['terminal_pid'], True, '0', False),
                     wake_barrier=True, checkpoint=lambda checkpoint: checkpoint,
                     respawn=lambda checkpoint: pytest.fail('respawn over a live provider'))
        slot._binding, slot._load = lambda: binding, lambda _binding: saved
        with pytest.raises(Blocked) as refused:
            slot._activate()
        assert str(refused.value) == 'wake_child_alive' and read_record(slot.path) == saved
    finally:
        child.kill()
        child.wait()
