"""Real Linux PTYs for the Pi keyboard boundary; no provider or daemon processes."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import select
import sys
import threading
import time

import pytest

if sys.platform != 'linux':
    pytest.skip('Linux residency terminal', allow_module_level=True)

import fcntl
import struct
import termios

from types import SimpleNamespace as NS

from ccbd import socket_client
from provider_backends.residency import pane_terminal, pi_tty


def eventually(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < deadline, 'terminal did not make progress'
        time.sleep(0.005)


def receive(fd, expected):
    data = b''
    while len(data) < len(expected):
        assert select.select([fd], [], [], 3)[0], data
        chunk = os.read(fd, 65536)
        assert chunk
        data += chunk
    assert data == expected


@contextmanager
def rig(tmp_path, monkeypatch):
    lease = tmp_path / 'worker-state' / 'lease.json'
    lease.parent.mkdir()
    path = str(tmp_path / 'relocated' / 'ccbd.sock')
    lease.write_text(json.dumps(dict(project_id='proj', mount_state='mounted', ccbd_pid=os.getpid(),
                                     generation=1, socket_path=path)))
    calls = []

    def wake(client, op, payload):
        calls.append((str(client._socket_path), op, payload))
        return {'status': 'accepted'}

    monkeypatch.setattr(socket_client.CcbdClient, 'request', wake)
    outer, pane = os.openpty()
    saved = [os.dup(0), os.dup(1)]
    original = termios.tcgetattr(pane)
    tty = None
    slaves = []

    def attach():
        master, slave = os.openpty()
        slaves.append(slave)
        tty.attach(master)
        return slave

    try:
        os.dup2(pane, 0)
        os.dup2(pane, 1)
        tty = pi_tty.NativeTerminal(dict(lease=str(lease), actor='alpha', project_id='proj'))
        tty.start()
        yield tty, outer, attach, calls, path, lease
    finally:
        try:
            if tty:
                tty.close()
            assert termios.tcgetattr(pane) == original
        finally:
            for fd, copy in enumerate(saved):
                os.dup2(copy, fd)
                os.close(copy)
            for fd in [outer, pane, *slaves]:
                os.close(fd)


def on_terminal(test):
    # Keep both dup2 and restoration inside the call phase: pytest replaces
    # descriptors between fixture setup, test execution and teardown.
    def run(tmp_path, monkeypatch):
        with rig(tmp_path, monkeypatch) as terminal:
            test(terminal, monkeypatch)
    return run


@on_terminal
def test_observe_codex_title_across_terminal_reads(rig, monkeypatch):
    tty, outer, attach, _, _, _ = rig
    monkeypatch.setattr(tty, '_observe_title', True)
    child = attach()
    os.write(child, b'\x1b]2;exact-')
    receive(outer, pi_tty.BRACKET + pi_tty.CLEAR + b'\x1b]2;exact-')
    assert tty.child_title is None
    os.write(child, b'session\x1b\\')
    eventually(lambda: tty.child_title == 'exact-session')
    tty.detach()
    attach()
    assert tty.child_title is None


@on_terminal
def test_unicode_wakes_before_enter_and_paste_crosses_publication(rig, monkeypatch):
    tty, outer, attach, calls, path, _ = rig
    char = '你'.encode()
    os.write(outer, b'\x1b[19~\x1b[A\r' + char[:1])  # F8, arrow and cold Enter
    eventually(lambda: tty.pending)
    assert not calls
    os.write(outer, char[1:])
    eventually(lambda: calls)
    assert calls == [(path, 'project_residency', {'action': 'wake', 'agent': 'alpha'})]
    slave = attach()
    os.write(outer, b'X\x7f\x1b[200~a\r\nb\x1b]52;c;secret\x07\x03')
    eventually(lambda: tty._draft.paste)
    tty.publish()
    assert not select.select([slave], [], [], 0.05)[0]
    os.write(outer, b'\x1b[201~\r')
    receive(slave, b'\x1b[200~' + char + b'a\nb\x1b[201~')
    tty.publish()
    os.write(outer, b'\x1bW\x03\r')
    receive(slave, b'\x1bW\x03\r')  # after publication every byte belongs to Pi
    assert not tty.freeze()


@on_terminal
def test_fragmented_wake_only_no_echo_resize_and_partial_io(rig, monkeypatch):
    tty, outer, attach, calls, _, _ = rig
    os.write(outer, b'\x1b')
    eventually(lambda: tty.pending)
    os.write(outer, b'W')
    eventually(lambda: calls)
    slave = attach()
    size = struct.pack('HHHH', 37, 123, 0, 0)
    fcntl.ioctl(outer, termios.TIOCSWINSZ, size)
    eventually(lambda: fcntl.ioctl(slave, termios.TIOCGWINSZ, bytes(8)) == size)
    tty.publish()
    receive(outer, b'\x1b[?2004h\x1b[2J\x1b[H')
    write = os.write

    def short(fd, data):
        return write(fd, data[:2] if fd in (tty._master, tty._writer) else data)

    monkeypatch.setattr(os, 'write', short)
    os.write(outer, b'no echo\r')
    receive(slave, b'no echo\r')
    os.write(slave, b'child\nonly')
    receive(outer, b'child\nonly')
    assert len(calls) == 1


@on_terminal
def test_frozen_input_thaws_raw_or_reactivates_after_close(rig, monkeypatch):
    tty, outer, attach, calls, _, _ = rig
    monkeypatch.setattr(pi_tty, 'RECENT_S', 0)
    monkeypatch.setattr(pi_tty, 'WAKE_RETRY_S', 0.01)
    slave = attach()
    tty.publish()
    assert tty.freeze()
    os.write(outer, b'\x1bW\r')
    eventually(lambda: tty.pending)
    assert not select.select([slave], [], [], 0)[0]
    tty.thaw()
    receive(slave, b'\x1bW\r')
    assert not calls
    os.write(outer, b'\x1b[200~text')
    receive(slave, b'\x1b[200~text')
    assert not tty.freeze()
    os.write(outer, b'\x1b[201~')
    receive(slave, b'\x1b[201~')
    assert tty.freeze()
    os.write(outer, b'next\r')
    eventually(lambda: tty.pending)
    replies = iter([{'status': 'blocked', 'reason': 'busy'}, {'status': 'accepted'}])

    def request():
        calls.append('wake')
        return next(replies)

    monkeypatch.setattr(tty, '_wake_once', request)
    tty.detach()
    eventually(lambda: len(calls) == 2)
    replacement = attach()
    tty.publish()
    receive(replacement, b'\x1b[200~next\x1b[201~')


@on_terminal
def test_confirmed_sleep_holds_shutdown_output_and_keeps_the_last_frame(rig, monkeypatch):
    tty, outer, attach, calls, _, _ = rig
    monkeypatch.setattr(pi_tty, 'RECENT_S', 0)
    slave = attach()
    tty.publish()
    receive(outer, b'\x1b[?2004h\x1b[2J\x1b[H')
    assert tty.freeze()
    # Pi's own shutdown: hide the cursor, clear, leave the alternate screen, scroll, pop the keyboard.
    os.write(slave, b'\x1b[?25l\x1b[2J\x1b[H\x1b[?1049l\r\npi is leaving\x1b[<u')
    eventually(lambda: tty._hold)  # held behind the boundary, never forwarded
    os.write(outer, b'draft')  # typed while the child closes
    eventually(lambda: tty.pending)
    tty.detach()  # the supervisor's confirmed close
    receive(outer, b'\x1b[?2026l\x1b[<u\x1b[>4;0m\x1b[0m\x1b[?2004h')  # keyboard modes only
    assert not select.select([outer], [], [], 0.05)[0]  # no shutdown byte, clear, cursor move or 1049l
    replacement = attach()
    tty.publish()
    receive(replacement, b'\x1b[200~draft\x1b[201~')  # the held keys wake once and paste once
    assert not select.select([outer], [], [], 0.05)[0]  # the retained frame takes no eager clear


@on_terminal
def test_refused_sleep_replays_held_display_output_in_order(rig, monkeypatch):
    tty, outer, attach, calls, _, _ = rig
    monkeypatch.setattr(pi_tty, 'RECENT_S', 0)
    slave = attach()
    tty.publish()
    receive(outer, b'\x1b[?2004h\x1b[2J\x1b[H')
    assert tty.freeze()
    os.write(slave, b'\x1b[?25lrefus')
    eventually(lambda: tty._hold)
    os.write(slave, b'al drawn\r\n')
    eventually(lambda: bytes(tty._hold).endswith(b'drawn\r\n'))
    tty.thaw()  # the close was refused: the child keeps its screen
    receive(outer, b'\x1b[?25lrefusal drawn\r\n')  # every held byte, in order
    os.write(slave, b'live again')
    receive(outer, b'live again')  # passthrough resumes after the replay
    tty.detach()


@on_terminal
def test_display_hold_is_bounded_and_overflows_to_ordered_passthrough(rig, monkeypatch):
    tty, outer, attach, calls, _, _ = rig
    monkeypatch.setattr(pi_tty, 'RECENT_S', 0)
    monkeypatch.setattr(pi_tty, 'LIMIT', 4096)
    slave = attach()
    tty.publish()
    receive(outer, b'\x1b[?2004h\x1b[2J\x1b[H')
    assert tty.freeze()
    os.write(slave, b'x' * 8192)
    eventually(lambda: not tty._preserve)  # the bound cancels preservation; it never discards bytes
    receive(outer, b'x' * 8192)
    tty.thaw()
    assert not select.select([outer], [], [], 0.05)[0]  # nothing is replayed twice after passthrough
    os.write(slave, b'kept flowing')
    receive(outer, b'kept flowing')  # the child kept draining the whole time
    tty.detach()


@on_terminal
def test_late_failure_cannot_discard_new_activation(rig, monkeypatch):
    tty, outer, attach, calls, _, _ = rig
    release = threading.Event()

    def delayed():
        calls.append('wake')
        if len(calls) == 1:
            release.wait(3)
            return {'status': 'blocked'}
        return {'status': 'accepted'}

    monkeypatch.setattr(tty, '_wake_once', delayed)
    os.write(outer, b'old')
    eventually(lambda: calls)
    old = tty._wake
    slave = attach()
    tty.publish()
    receive(slave, b'\x1b[200~old\x1b[201~')
    tty.detach()
    os.write(outer, b'fresh')
    eventually(lambda: len(calls) == 2)
    release.set()
    old.join(3)
    replacement = attach()
    tty.publish()
    receive(replacement, b'\x1b[200~fresh\x1b[201~')


@on_terminal
def test_mismatched_lease_clears_input_without_contacting_daemon(rig, monkeypatch):
    tty, outer, attach, calls, _, lease = rig
    lease.write_text(json.dumps(dict(project_id='other', mount_state='mounted', ccbd_pid=1, generation=1)))
    os.write(outer, b'private')
    receive(outer, b'\x1b[?2004h\r\nWake failed; draft discarded. Type to retry.\r\n')
    assert not calls and not tty.pending
    slave = attach()
    tty.publish()
    os.write(outer, b'live')
    receive(slave, b'live')


@on_terminal
def test_exhausted_wake_rearms_and_does_not_leak_a_failed_draft(rig, monkeypatch):
    tty, outer, attach, calls, _, _ = rig
    monkeypatch.setattr(pi_tty, 'WAKE_RETRY_S', 0.01)

    def refused():
        calls.append('offline')
        raise OSError('daemon unavailable')

    monkeypatch.setattr(tty, '_wake_once', refused)
    os.write(outer, b'failed')
    receive(outer, b'\x1b[?2004h\r\nWake failed; draft discarded. Type to retry.\r\n')
    assert calls == ['offline'] * 3
    monkeypatch.delattr(tty, '_wake_once')
    os.write(outer, b'retry')
    eventually(lambda: len(calls) == 4)
    slave = attach()
    tty.publish()
    receive(slave, b'\x1b[200~retry\x1b[201~')


@on_terminal
def test_retry_retains_draft_and_sleeping_frame(rig, monkeypatch):
    tty, outer, attach, calls, _, _ = rig
    monkeypatch.setattr(tty, '_retain_draft_on_failed_wake', True)
    replies = iter([{'status': 'blocked'}, {'status': 'accepted'}])

    def wake():
        calls.append('wake')
        return next(replies)

    monkeypatch.setattr(tty, '_wake_once', wake)
    tty.restore_frame(b'previous screen')
    receive(outer, pi_tty.BRACKET + b'previous screen')
    os.write(outer, b'\x1b[12;25R\x1b[I\r')
    eventually(lambda: tty.input_epoch > 0)
    assert not tty.pending and not calls
    os.write(outer, b'first ')
    eventually(lambda: len(calls) == 1 and tty._wake is None)
    assert tty.pending and tty.frame_ready
    os.write(outer, b'second\r')
    eventually(lambda: len(calls) == 2)
    attach()
    drafts = []
    assert tty.publish_frontend_draft(lambda draft: drafts.append(draft) or True)
    assert drafts == ['first second']


@contextmanager
def parked_wrapper(tmp_path, monkeypatch, **overrides):
    """A parked PaneTerminal wrapper on real PTYs; the daemon's answer to typed keys is recorded."""
    lease = tmp_path / 'worker-state' / 'lease.json'
    lease.parent.mkdir()
    path = str(tmp_path / 'relocated' / 'ccbd.sock')
    lease.write_text(json.dumps(dict(project_id='proj', mount_state='mounted', ccbd_pid=os.getpid(),
                                     generation=1, socket_path=path)))
    calls = []

    def wake(client, op, payload):
        calls.append((str(client._socket_path), op, payload))
        return {'status': 'accepted'}

    monkeypatch.setattr(socket_client.CcbdClient, 'request', wake)
    options = NS(editor=str(tmp_path / 'residency.sock'), lease=str(lease), record=str(tmp_path / 'frame'),
                 actor='alpha', project='proj', launch='launch', omp_collab=False, frontend=None,
                 waking=False, parked=True, command=':')
    for key, value in overrides.items():
        setattr(options, key, value)
    outer, pane = os.openpty()
    saved = [os.dup(0), os.dup(1)]
    original = termios.tcgetattr(pane)
    relay = None
    try:
        os.dup2(pane, 0)
        os.dup2(pane, 1)
        relay = pane_terminal.PaneTerminal(options)
        relay.terminal.start()
        yield relay, outer, calls, path, options
    finally:
        try:
            if relay:
                relay.close()
            assert termios.tcgetattr(pane) == original
        finally:
            for fd, copy in enumerate(saved):
                os.dup2(copy, fd)
                os.close(copy)
            os.close(outer)
            os.close(pane)


def on_wrapper(test):
    def run(tmp_path, monkeypatch):
        with parked_wrapper(tmp_path, monkeypatch) as bundle:
            test(bundle)
    return run


@on_wrapper
def test_pane_terminal_wrapper_wakes_on_first_complete_input(bundle):
    relay, outer, calls, path, _ = bundle
    assert relay.phase == 'parked' and relay.child is None
    os.write(outer, b'hello')  # the first complete key asks the daemon to wake, before any Enter
    eventually(lambda: calls)
    assert calls == [(path, 'project_residency', {'action': 'wake', 'agent': 'alpha'})]
    os.write(outer, b' again\r')  # later keys only buffer: no second request, no child, nothing sent raw
    eventually(lambda: ''.join(relay.terminal._draft.text) == 'hello again\n')
    assert calls == [(path, 'project_residency', {'action': 'wake', 'agent': 'alpha'})]
    assert relay.child is None


@on_wrapper
def test_every_pane_terminal_wrapper_enables_typed_wake(bundle):
    relay, _, _, _, options = bundle
    assert relay.terminal._wake_on_input is True  # Pi and OpenCode launch without --frontend
    assert pane_terminal.PaneTerminal(NS(**{**options.__dict__, 'omp_collab': True})).terminal._wake_on_input
    for frontend in ('claude', 'codex'):
        assert pane_terminal.PaneTerminal(NS(**{**options.__dict__, 'frontend': frontend})).terminal._wake_on_input


def test_unpaired_terminal_drains_without_reading_keyboard(tmp_path):
    # A mailbox response can outgrow the PTY buffer even with nobody watching.
    master, slave = os.openpty()
    saved = os.dup(0)
    reader, writer = os.pipe()
    terminal = None
    try:
        os.dup2(reader, 0)
        terminal = pi_tty.NativeTerminal(dict(actor='a', project_id='p', lease=tmp_path / 'lease.json'))
        terminal.attach(master)
        terminal.publish()
        assert not terminal.enabled and not terminal.active
        os.write(writer, b'not a terminal')
        os.set_blocking(slave, False)
        chunk = b'z' * 4096
        sent = 0
        deadline = time.monotonic() + 3
        while sent < 256 * 1024:
            assert time.monotonic() < deadline
            assert select.select([], [slave], [], 2)[1]
            sent += os.write(slave, chunk)
        assert select.select([reader], [], [], 0)[0]
    finally:
        if terminal:
            terminal.close()
        os.dup2(saved, 0)
        for fd in (saved, slave, reader, writer):
            os.close(fd)
