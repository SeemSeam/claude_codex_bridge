"""Human keyboard admitted before publication: only the keys read afterwards reach the child.

Real Linux PTYs stand for the person's terminal; no provider or daemon process runs.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
import select
import socket
import sys
import threading
import time
from types import SimpleNamespace as NS

import pytest

if sys.platform != 'linux':
    pytest.skip('Linux residency terminal', allow_module_level=True)

import termios

from provider_backends.residency import local_editor, pane_terminal, pi_tty, transport, wake_receipt
from provider_backends.residency.frontend_pane import FrontendPane
from provider_backends.residency.native_pane import NativeConflict
from storage.atomic import atomic_write_json

ADMIT = pane_terminal.ADMIT
DEADLINE = 5
PROBE = dict(pid=4242, runtime_instance_id='gen', terminal_input_epoch=7)
LEASE = dict(ccbd_pid=os.getpid(), generation=1, project_id='project', mount_state='mounted')


def eventually(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < deadline, 'terminal did not make progress'
        time.sleep(0.005)


def read_until(fd, expected):
    """Read exactly ``expected`` from ``fd``: any other byte, before or after, fails."""
    data = b''
    while len(data) < len(expected):
        assert select.select([fd], [], [], 3)[0], (data, expected)
        chunk = os.read(fd, 65536)
        assert chunk
        data += chunk
    assert data == expected


def nothing(fd, wait=0.05):
    assert not select.select([fd], [], [], wait)[0]


@contextmanager
def screen(tmp_path):
    """A real terminal device as fd 0 and 1: ``outer`` is the person's keyboard and the screen."""
    lease = tmp_path / 'lease.json'
    atomic_write_json(lease, LEASE)
    outer, pane = os.openpty()
    saved = [os.dup(0), os.dup(1)]
    original = termios.tcgetattr(pane)
    try:
        os.dup2(pane, 0)
        os.dup2(pane, 1)
        yield NS(outer=outer, lease=lease)
    finally:
        assert termios.tcgetattr(pane) == original  # every terminal restored the device before leaving
        for fd, copy in enumerate(saved):
            os.dup2(copy, fd)
            os.close(copy)
        for fd in (outer, pane):
            os.close(fd)


@contextmanager
def keyboard(tmp_path, **options):
    """The relay's terminal on a real PTY; ``attach`` starts a child side the keys can reach."""
    with screen(tmp_path) as rig:
        tty, slaves = None, []

        def attach(terminal=None):
            master, slave = os.openpty()
            slaves.append(slave)
            (terminal or tty).attach(master)
            return slave

        try:
            tty = pi_tty.NativeTerminal(dict(lease=str(rig.lease), actor='alpha', project_id='project',
                                             wake_on_input=False, **options))
            tty.start()
            yield NS(tty=tty, outer=rig.outer, attach=attach, lease=rig.lease)
        finally:
            try:
                if tty:
                    tty.close()
            finally:
                for fd in slaves:
                    os.close(fd)


def on_keyboard(test):
    # Keep both dup2 and restoration inside the call phase: pytest replaces
    # descriptors between fixture setup, test execution and teardown.
    def run(tmp_path, monkeypatch):
        with keyboard(tmp_path) as rig:
            test(rig, monkeypatch)
    return run


def attached(rig):
    """A child side attached to the terminal with the screen drained; the keyboard is fenced."""
    slave = rig.attach()
    read_until(rig.outer, pi_tty.BRACKET + pi_tty.CLEAR)
    return slave


# -- the keyboard boundary ----------------------------------------------------------------------

@on_keyboard
def test_admission_forwards_only_later_keys_and_never_replays_the_draft(rig, monkeypatch):
    tty, outer = rig.tty, rig.outer
    slave = attached(rig)
    os.write(outer, b'old draft')
    eventually(lambda: tty.pending)
    assert not tty.admitted and not tty.admit_input(input_epoch=tty.input_epoch - 1)  # a stale probe
    epoch = tty.input_epoch
    assert tty.admit_input(input_epoch=epoch) is True
    assert tty.admitted and tty.pending and tty.input_epoch == epoch
    nothing(slave)  # the draft is not answered into the child
    assert tty.admit_input(input_epoch=epoch) is True and tty.admit_input() is True  # idempotent
    nothing(slave)
    os.write(outer, b'\x1b[B\r\x7f')  # Down, Enter, Backspace: a person's answer to a selection menu
    read_until(slave, b'\x1b[B\r\x7f')  # raw, exactly as typed: no paste wrapper, no decoded substitute
    nothing(slave)
    assert tty.pending  # the draft still waits for its publication


@on_keyboard
def test_admission_refuses_unresolved_boundaries_and_changes_nothing(rig, monkeypatch):
    tty, outer = rig.tty, rig.outer
    slave = attached(rig)
    assert not tty.admit_input(input_epoch=tty.input_epoch - 1)  # input moved since the daemon's probe
    with tty._lock:  # the pump cannot read what the person just typed
        os.write(outer, b'x')
        assert select.select([0], [], [], 0)[0]
        assert not tty.admit_input(input_epoch=tty.input_epoch)
    eventually(lambda: ''.join(tty._draft.text) == 'x')  # it joined the draft instead
    os.write(outer, b'\x1b[')
    eventually(lambda: tty._draft.incomplete())
    assert not tty.admit_input(input_epoch=tty.input_epoch)  # a split escape sequence
    os.write(outer, b'200~past')
    eventually(lambda: tty._draft.paste)
    assert not tty.admit_input(input_epoch=tty.input_epoch)  # an unterminated paste
    assert not tty.admitted and not select.select([slave], [], [], 0)[0]
    os.write(outer, b'\x1b[201~')
    eventually(lambda: not tty._draft.incomplete())
    assert tty.admit_input(input_epoch=tty.input_epoch) is True
    nothing(slave)  # neither the paste nor the escape reached the child


@on_keyboard
def test_publication_after_admission_installs_the_held_draft_exactly_once(rig, monkeypatch):
    monkeypatch.setattr(pi_tty, 'RECENT_S', 0)
    tty, outer = rig.tty, rig.outer
    slave = attached(rig)
    os.write(outer, b'old\r\n')
    eventually(lambda: tty.pending)
    assert tty.admit_input(input_epoch=tty.input_epoch)
    installed = []
    assert tty.publish_draft(lambda draft: installed.append(draft) or True) is True
    assert installed == ['old'] and not tty.admitted and not tty.pending
    assert tty.publish_draft(lambda draft: pytest.fail('installed twice')) is True
    os.write(outer, b'new')
    read_until(slave, b'new')
    nothing(slave)


@on_keyboard
def test_publication_after_admission_never_overwrites_and_keeps_the_draft_until_it_fits(rig, monkeypatch):
    monkeypatch.setattr(pi_tty, 'RECENT_S', 0)
    tty, outer = rig.tty, rig.outer
    slave = attached(rig)
    os.write(outer, b'old')
    eventually(lambda: tty.pending)
    assert tty.admit_input(input_epoch=tty.input_epoch)
    os.write(outer, b'human')  # the person's own text reached the composer live
    read_until(slave, b'human')
    eventually(lambda: tty.input_quiet)
    attempts = []

    def conflict(draft):  # the composer no longer matches the digest: someone typed since
        attempts.append(draft)
        return False

    assert tty.publish_frontend_draft(conflict) is False
    assert attempts == ['old'] and tty.admitted and tty.pending
    nothing(slave)  # the refusal synthesized nothing
    assert tty.publish_frontend_draft(lambda draft: attempts.append(draft) or True) is True
    assert attempts == ['old', 'old'] and not tty.pending and not tty.admitted


@on_keyboard
def test_reconcile_fences_the_persons_keys_while_the_editor_is_open(rig, monkeypatch):
    monkeypatch.setattr(pi_tty, 'RECENT_S', 0)
    tty, outer = rig.tty, rig.outer
    slave = attached(rig)
    os.write(outer, b'old')
    eventually(lambda: tty.pending)
    assert tty.admit_input(input_epoch=tty.input_epoch)

    def install(draft):
        assert draft == 'old'
        os.write(outer, b'\x1b[B\x7f')
        nothing(slave, wait=0.2)  # held at the fence: no key reaches the external editor
        assert tty.control_input(b'\x07')  # the relay's own editor key is what crosses it
        return True

    assert tty.publish_frontend_draft(install) is True
    read_until(slave, b'\x07\x1b[B\x7f')  # the editor key, then exactly the keys typed, raw and in order
    nothing(slave)
    assert not tty.admitted and not tty.pending


@on_keyboard
def test_reconcile_waits_for_a_quiet_keyboard(rig, monkeypatch):
    monkeypatch.setattr(pi_tty, 'RECENT_S', 10)
    tty, outer = rig.tty, rig.outer
    slave = attached(rig)
    os.write(outer, b'old')
    eventually(lambda: tty.pending)
    assert tty.admit_input(input_epoch=tty.input_epoch)
    os.write(outer, b'k')
    read_until(slave, b'k')
    assert not tty.publish_frontend_draft(lambda draft: pytest.fail('installed over a busy keyboard'))
    assert tty.admitted and tty.pending
    monkeypatch.setattr(pi_tty, 'RECENT_S', 0)
    installed = []
    assert tty.publish_frontend_draft(lambda draft: installed.append(draft) or True) is True
    assert installed == ['old']


@on_keyboard
def test_detach_keeps_the_held_draft_for_the_next_wake_and_a_failed_start_drops_it(rig, monkeypatch):
    tty, outer = rig.tty, rig.outer
    slave = attached(rig)
    os.write(outer, b'old')
    eventually(lambda: tty.pending)
    assert tty.admit_input(input_epoch=tty.input_epoch)
    os.write(outer, b'new')
    read_until(slave, b'new')
    tty.detach(preserve_draft=True)  # the child left while its question was still open
    read_until(outer, pi_tty.RESET + pi_tty.BRACKET + pi_tty.CLEAR)
    assert tty.pending and not tty.admitted
    os.write(outer, b' more')
    eventually(lambda: ''.join(tty._draft.text) == 'old more')  # the held draft stays ahead of later typing
    replacement = rig.attach()
    read_until(outer, pi_tty.CLEAR)
    tty.publish()
    read_until(replacement, b'\x1b[200~old more\x1b[201~')  # pasted once, in order, at the next wake
    tty.detach()
    read_until(outer, pi_tty.RESET + pi_tty.BRACKET + pi_tty.CLEAR)  # a teardown resets the screen
    slave = rig.attach()
    read_until(outer, pi_tty.CLEAR)
    os.write(outer, b'unpublished')
    eventually(lambda: tty.pending)
    assert tty.admit_input() is True
    tty.detach(preserve_draft=False)  # a failed startup is not a hibernation
    assert not tty.pending and not tty.admitted


@on_keyboard
def test_admission_needs_an_attached_child_and_never_cuts_a_frozen_boundary(rig, monkeypatch):
    monkeypatch.setattr(pi_tty, 'RECENT_S', 0)
    tty, outer = rig.tty, rig.outer
    assert not tty.admit_input()  # parked: there is no child to answer
    slave = attached(rig)
    tty.publish()
    assert tty.admit_input() is True  # already the child's: nothing changes
    os.write(outer, b'live')
    read_until(slave, b'live')
    assert tty.freeze() and not tty.admit_input()  # a cooperative close holds the boundary
    tty.thaw()


# -- the relay ----------------------------------------------------------------------------------

class _Terminal:
    """Records what the relay asks of its terminal; the pty master stays open like the real one."""

    def __init__(self, *, refuse=False):
        self.master, self.refuse = None, refuse
        self.input_epoch = self.input_quiet = 0
        self.pending = self.frame_ready = False
        self.child_title = None
        self.admitted = False
        self.asked = []

    def attach(self, master):
        self.master = master

    def detach(self, *, preserve_draft=False):
        self.close()

    def publish(self):
        pass

    def drain_exit(self):
        pass

    def control_input(self, data):
        self.asked.append(('control', bytes(data)))
        return True

    def admit_input(self, *, input_epoch=None):
        self.asked.append(('admit', input_epoch))
        if self.admitted:  # idempotent, like the real boundary
            return True
        self.admitted = not self.refuse
        return self.admitted

    def close(self):
        if self.master is not None:
            os.close(self.master)
            self.master = None


def _relay(monkeypatch, tmp_path, *, refuse=False, frontend=None, phase='waking'):
    monkeypatch.setattr(os, 'get_terminal_size', lambda *_: os.terminal_size((80, 24)))
    relay = pane_terminal.PaneTerminal.__new__(pane_terminal.PaneTerminal)
    relay.options = NS(actor='alpha', launch='launch', frontend=frontend, project='project', editor=str(tmp_path / 'r'),
                       lease=str(tmp_path / 'lease.json'))
    relay.terminal = _Terminal(refuse=refuse)
    relay.child = relay.generation = relay.editor_digest = None
    relay.phase = 'parked'
    relay.start('exec sleep 60')
    relay.phase = phase
    return relay


class _Daemon:
    """The daemon's end of one relay connection; the relay serves it in a thread like its loop does."""

    def __init__(self, relay, request):
        self.server, self.client = socket.socketpair()
        self.client.settimeout(DEADLINE)
        self.error = None
        if request is not None:
            transport.send(self.client, request)  # queued before the relay can refuse the connection
        self.thread = threading.Thread(target=self._serve, args=(relay, request), daemon=True)
        self.thread.start()
        if request is not None:
            self.answer = transport.receive(self.client)

    def _serve(self, relay, request):
        try:
            relay.handle(self.server)
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            self.error = exc
            try:
                transport.send(self.server, {'error': 'pane_terminal_request_failed'})
            except OSError:
                pass
        finally:
            self.server.close()

    def close(self):
        self.client.close()
        self.thread.join(DEADLINE)
        assert not self.thread.is_alive(), 'the relay never finished serving the connection'


def _lease(tmp_path, relay, **fields):
    atomic_write_json(tmp_path / 'lease.json', dict(LEASE, **fields))


def _admit(relay, **overrides):
    request = dict(operation=ADMIT, actor='alpha', launch='launch', native=dict(instance=relay.generation, pid=relay.child.pid),
                   child=relay.child.pid, generation=relay.generation, input_epoch=0)
    return dict(request, **overrides)


STATUS = dict(operation='status', actor='alpha', launch='launch')


def test_relay_admits_its_probed_child_and_reports_the_admission_apart_from_publication(tmp_path, monkeypatch):
    relay = _relay(monkeypatch, tmp_path, frontend='codex')
    try:
        _lease(tmp_path, relay)
        daemon = _Daemon(relay, STATUS)
        assert daemon.answer['human_input_supported'] is True and daemon.answer['human_input_admitted'] is False
        daemon.close()
        daemon = _Daemon(relay, _admit(relay))
        assert daemon.answer == dict(admitted=True, phase='waking', generation=relay.generation,
                                     child=wake_receipt.child_identity(relay.child.pid), input_epoch=0)
        daemon.close()
        assert relay.terminal.asked == [('admit', 0)] and relay.phase == 'waking'  # the keyboard, not a publication
        daemon = _Daemon(relay, STATUS)
        assert daemon.answer['human_input_admitted'] is True and daemon.answer['phase'] == 'waking'
        daemon.close()
        daemon = _Daemon(relay, _admit(relay))  # idempotent: the same answer, nothing opened twice
        assert daemon.answer['admitted'] is True and relay.terminal.asked == [('admit', 0), ('admit', 0)]
        daemon.close()
    finally:
        relay.close()


@pytest.mark.parametrize('override', [
    dict(native={'instance': None, 'pid': os.getpid()}),  # a process outside the child's tree
    dict(native={'instance': None, 'pid': True}),
    dict(child=1),  # another child than the one probed
    dict(generation='another'),  # the probed editor is gone and replaced
])
def test_relay_refuses_a_request_that_does_not_name_its_probed_child(tmp_path, monkeypatch, override):
    relay = _relay(monkeypatch, tmp_path, frontend='codex')
    try:
        _lease(tmp_path, relay)
        daemon = _Daemon(relay, _admit(relay, **override))
        assert daemon.answer == {'error': 'editor_unknown'}
        daemon.close()
        assert relay.terminal.asked == [] and not relay.terminal.admitted
    finally:
        relay.close()


@pytest.mark.parametrize('epoch', ['0', None, 1.0])
def test_relay_refuses_an_admission_without_an_integer_input_epoch(tmp_path, monkeypatch, epoch):
    relay = _relay(monkeypatch, tmp_path)
    try:
        _lease(tmp_path, relay)
        daemon = _Daemon(relay, _admit(relay, input_epoch=epoch))
        assert daemon.answer == {'error': 'input_active'}
        daemon.close()
        assert relay.terminal.asked == [] and not relay.terminal.admitted
    finally:
        relay.close()


def test_relay_reports_a_refusing_boundary_as_input_active(tmp_path, monkeypatch):
    relay = _relay(monkeypatch, tmp_path, refuse=True)
    try:
        _lease(tmp_path, relay)
        daemon = _Daemon(relay, _admit(relay))
        assert daemon.answer == {'error': 'input_active'}
        daemon.close()
        assert relay.terminal.asked == [('admit', 0)] and not relay.terminal.admitted
        assert all(kind != 'control' for kind, _ in relay.terminal.asked)  # no editor key, no answer
    finally:
        relay.close()


@pytest.mark.parametrize('phase', ['parked', 'wake_failed', 'quiescing', 'exit_failed'])
def test_relay_refuses_admission_outside_a_waking_or_resident_pane(tmp_path, monkeypatch, phase):
    relay = _relay(monkeypatch, tmp_path, phase=phase)
    try:
        _lease(tmp_path, relay)
        daemon = _Daemon(relay, _admit(relay))
        assert daemon.answer == {'error': 'pane_terminal_phase_conflict'}
        daemon.close()
        assert relay.terminal.asked == []
    finally:
        relay.close()


@pytest.mark.parametrize('fields,reason', [
    (dict(actor='beta'), 'session_conflict'), (dict(launch='other'), 'session_conflict'),
])
def test_admission_is_authenticated_by_actor_and_launch(tmp_path, monkeypatch, fields, reason):
    relay = _relay(monkeypatch, tmp_path)
    try:
        _lease(tmp_path, relay)
        daemon = _Daemon(relay, _admit(relay, **fields))
        daemon.close()
        assert isinstance(daemon.error, PermissionError) and str(daemon.error) == reason
        assert relay.terminal.asked == []
    finally:
        relay.close()


def test_admission_is_authenticated_by_the_mounted_lease(tmp_path, monkeypatch):
    relay = _relay(monkeypatch, tmp_path)
    try:
        for fields in (dict(ccbd_pid=1), dict(project_id='other'), dict(mount_state='unmounted')):
            _lease(tmp_path, relay, **fields)
            daemon = _Daemon(relay, _admit(relay))
            daemon.close()
            assert isinstance(daemon.error, PermissionError) and str(daemon.error) == 'lease_conflict'
        assert relay.terminal.asked == []
    finally:
        relay.close()


# -- the binding --------------------------------------------------------------------------------

def _pane(monkeypatch, *, terminal, answer=None, uses_terminal=True):
    """A binding whose terminal transport is a recording fake."""
    pane = local_editor.LocalEditorPane.__new__(local_editor.LocalEditorPane)
    pane.runtime, pane.launch = NS(agent_name='alpha', provider='codex'), {'ccb_session_id': 'launch'}
    pane.uses_pane_terminal = uses_terminal
    events, sent = [], []
    pane.terminal_status = lambda: events.append('status') or dict(terminal)

    @contextmanager
    def connection():
        events.append('connect')
        yield object()

    pane._terminal_connection = connection
    monkeypatch.setattr(local_editor.transport, 'send',
                        lambda conn, data: (events.append(data['operation']), sent.append(data)))
    monkeypatch.setattr(local_editor.transport, 'receive', lambda conn, limit=0: events.append('receive') or answer)
    return pane, events, sent


def _terminal(**fields):
    return {**dict(phase='waking', child=PROBE['pid'], generation='gen', input_epoch=7, human_input_supported=True),
            **fields}


def test_binding_refuses_a_relay_without_the_capability_and_never_publishes_instead(monkeypatch):
    legacy = dict(phase='waking', child=PROBE['pid'], generation='gen', input_epoch=7, barrier=wake_receipt.BARRIER)
    pane, events, sent = _pane(monkeypatch, terminal=legacy)
    with pytest.raises(NativeConflict) as refused:
        pane.admit_human_input(PROBE)
    assert refused.value.reason == 'human_input_unsupported'
    assert events == ['status'] and sent == []
    pane, events, sent = _pane(monkeypatch, terminal=legacy, uses_terminal=False)
    with pytest.raises(NativeConflict) as refused:
        pane.admit_human_input(PROBE)
    assert refused.value.reason == 'human_input_unsupported' and events == []


def test_binding_refuses_another_generation_or_child_than_the_probe(monkeypatch):
    pane, events, sent = _pane(monkeypatch, terminal=_terminal(generation='another'))
    with pytest.raises(NativeConflict) as refused:
        pane.admit_human_input(PROBE)
    assert refused.value.reason == 'generation_changed' and sent == []
    pane, events, sent = _pane(monkeypatch, terminal=_terminal(child=None))
    with pytest.raises(NativeConflict) as refused:
        pane.admit_human_input(PROBE)
    assert refused.value.reason == 'generation_changed' and sent == []


def test_binding_asks_the_daemon_to_probe_again_when_input_moved_since_its_probe(monkeypatch):
    pane, events, sent = _pane(monkeypatch, terminal=_terminal(input_epoch=8))
    assert pane.admit_human_input(PROBE) is False
    assert events == ['status'] and sent == []


def test_binding_sends_the_probed_identity_and_returns_the_relays_verdict(monkeypatch):
    reply = dict(admitted=True, phase='waking', generation='gen', child=[PROBE['pid'], 99, PROBE['pid']], input_epoch=7)
    pane, events, sent = _pane(monkeypatch, terminal=_terminal(), answer=reply)
    assert pane.admit_human_input(PROBE) is True
    assert events == ['status', 'connect', ADMIT, 'receive']
    assert sent == [dict(operation=ADMIT, actor='alpha', launch='launch', native=dict(instance='gen', pid=PROBE['pid']),
                         child=PROBE['pid'], generation='gen', input_epoch=7)]
    # A refusal from the relay is not an admission.
    pane, events, sent = _pane(monkeypatch, terminal=_terminal(), answer={'error': 'input_active'})
    assert pane.admit_human_input(PROBE) is False
    # An answer naming another child or epoch than the request's is a protocol violation.
    for broken in (dict(reply, child=[7, 1, 7]), dict(reply, input_epoch=8), dict(reply, generation='other'),
                   dict(reply, admitted=False), {'phase': 'waking'}):
        pane, events, sent = _pane(monkeypatch, terminal=_terminal(), answer=broken)
        with pytest.raises(NativeConflict) as refused:
            pane.admit_human_input(PROBE)
        assert refused.value.reason == 'native_unknown'
    # Already admitted: idempotent, nothing is sent.
    pane, events, sent = _pane(monkeypatch, terminal=_terminal(human_input_admitted=True))
    assert pane.admit_human_input(PROBE) is True and events == ['status'] and sent == []


# -- a live relay -------------------------------------------------------------------------------

@contextmanager
def served(relay):
    """The binding's terminal connection: one authenticated request served by the relay's handler."""
    daemon = _Daemon(relay, None)
    try:
        yield daemon.client
    finally:
        daemon.close()


def test_a_live_relay_admits_the_persons_keyboard_and_the_publication_reconciles_the_draft(tmp_path, monkeypatch):
    monkeypatch.setattr(pi_tty, 'RECENT_S', 0)
    monkeypatch.setattr(os, 'get_terminal_size', lambda *_: os.terminal_size((80, 24)))
    with screen(tmp_path) as rig:
        editor = tmp_path / 'ccb-codex' / 'residency.sock'
        editor.parent.mkdir(mode=0o700)
        relay = pane_terminal.PaneTerminal(NS(actor='alpha', launch='launch', frontend='codex', project='project',
                                              lease=str(rig.lease), editor=str(editor), parked=True, waking=False))
        try:
            relay.start('exec cat')  # a child that reads its keyboard and shows exactly what it got
            relay.phase = 'waking'
            pane = FrontendPane.__new__(FrontendPane)
            pane.runtime, pane.launch, pane.frontend = NS(agent_name='alpha', provider='codex'), {'ccb_session_id': 'launch'}, 'codex'
            pane.uses_pane_terminal = True
            pane._terminal_connection = lambda: served(relay)
            installed = []
            relay.frontend_install = lambda native, draft: installed.append(draft) or True
            outer, tty = rig.outer, relay.terminal
            read_until(outer, pi_tty.BRACKET + pi_tty.CLEAR)
            os.write(outer, b'old')  # typed while the editor shows a question nobody can answer yet
            eventually(lambda: tty.pending)
            probe = dict(pid=relay.child.pid, runtime_instance_id=relay.generation, terminal_input_epoch=tty.input_epoch)
            assert pane.admit_human_input(probe) is True
            assert relay.phase == 'waking' and installed == [] and pane.terminal_status()['human_input_admitted'] is True
            nothing(outer)
            os.write(outer, b'\x1b[B\r')  # the person answers the question
            read_until(outer, b'\x1b[B\r')  # exactly the keys typed since: the draft was not replayed
            nothing(outer)
            eventually(lambda: pane.publish_wake(probe))  # the composer is back: the ordinary publication
            assert installed == ['old'] and relay.phase == 'resident'
            status = pane.terminal_status()
            assert status['human_input_admitted'] is False and status['pending_input'] is False
            nothing(outer)  # the draft went to the editor, not through the keyboard
            os.write(outer, b'new')
            read_until(outer, b'new')
        finally:
            relay.close()
