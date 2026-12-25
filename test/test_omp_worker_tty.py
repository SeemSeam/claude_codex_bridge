"""Real Linux PTYs for the OMP pane's keyboard: typeahead, the wake request, the handover and the sleep veto.

No provider and no daemon process: the child is a PTY slave and the daemon's RPC is recorded."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
import select
import struct
import sys
import threading
import time
from types import SimpleNamespace as NS

import pytest

if sys.platform != 'linux':
    pytest.skip('dedicated OMP workers run on Linux only', allow_module_level=True)

import termios

from ccbd import socket_client
from provider_backends.omp import worker as worker_module
from provider_backends.omp import worker_tty
from test_omp_worker_residency import BEFORE, CHECKPOINT, pane as output_pane
from test_residency_omp_modes import _request


def eventually(predicate):
    deadline = time.monotonic() + 3
    while not predicate():
        assert time.monotonic() < deadline, 'the terminal did not make progress'
        time.sleep(0.005)


def receive(fd, expected):
    data = b''
    while len(data) < len(expected):
        assert select.select([fd], [], [], 3)[0], data
        chunk = os.read(fd, 65536)
        assert chunk
        data += chunk
    assert data == expected


def quiet(fd):
    """Nothing reached this terminal."""
    assert not select.select([fd], [], [], 0.1)[0]


def packet(fd, wait):
    """One read from the terminal within ``wait`` seconds; ``b''`` when nothing arrived in time."""
    return os.read(fd, 65536) if select.select([fd], [], [], wait)[0] else b''


@contextmanager
def rig(tmp_path, monkeypatch, *, paired=True):
    """A 28x66 pane terminal on the worker's stdin and stdout, with the mounted lease of project ``proj``.

    ``attach`` opens the PTY of a new child on the display and returns its slave; ``calls`` records
    the daemon RPCs. Without ``paired`` the worker's stdin is not the pane: the display stays
    output-only.
    """
    lease = tmp_path / 'ccb' / 'lease.json'
    lease.parent.mkdir()
    path = str(tmp_path / 'relocated' / 'ccbd.sock')
    lease.write_text(json.dumps(dict(project_id='proj', mount_state='mounted', ccbd_pid=os.getpid(),
                                     generation=3, socket_path=path)))
    calls = []

    def wake(client, op, payload):
        calls.append((str(client._socket_path), op, payload))
        return {'status': 'accepted'}

    monkeypatch.setattr(socket_client.CcbdClient, 'request', wake)
    monkeypatch.setenv('TERM', 'xterm-256color')
    monkeypatch.setenv('CCB_CALLER_ACTOR', 'alpha')
    monkeypatch.setenv('CCB_SESSION_ID', 'launch')
    monkeypatch.setenv('CCB_OMP_COMPOSER_SOCKET', str(tmp_path / 'editor.sock'))
    outer, pane = os.openpty()
    fcntl.ioctl(pane, termios.TIOCSWINSZ, struct.pack('HHHH', 28, 66, 0, 0))
    saved, slaves = [os.dup(0), os.dup(1)], []
    original = termios.tcgetattr(pane)
    display = None
    try:
        if paired:
            os.dup2(pane, 0)
        os.dup2(pane, 1)
        display = worker_tty.NativeDisplay(lease=str(lease), actor='alpha')
        display.start()

        def attach():
            master, slave = os.openpty()
            slaves.append(slave)
            display.attach(master)
            return slave

        yield display, outer, attach, calls, path, lease
    finally:
        # While fd 1 is still the pane: the relay's close puts the pane's own modes back.
        if display is not None:
            display.close()
        termios.tcflush(1, termios.TCIFLUSH)
        for fd, copy in enumerate(saved):
            os.dup2(copy, fd)
            os.close(copy)
        assert termios.tcgetattr(pane) == original  # the pane's own modes return with the worker
        for fd in (outer, pane, *slaves):
            os.close(fd)


@contextmanager
def slept(monkeypatch, *, hold=0.3, arm=30.0):
    """A pane whose child's sleep was confirmed: it keeps that child's last frame, and the next child's
    history clear is awaited for ``arm`` seconds and its first repaint held for ``hold`` seconds."""
    monkeypatch.setattr(worker_tty, 'WAKE_HOLD_S', hold)
    monkeypatch.setattr(worker_tty, 'WAKE_ARM_S', arm)
    with output_pane(monkeypatch) as (display, outer, child, end):
        end(child())
        assert display.freeze()
        display.detach(sleeping=True)
        receive(outer, worker_tty.RETAIN)
        yield display, outer, child, end


def test_a_printable_key_wakes_once_and_the_draft_is_pasted_once_at_publication(tmp_path, monkeypatch):
    with rig(tmp_path, monkeypatch) as (display, outer, attach, calls, path, _):
        char = '你'.encode()
        os.write(outer, b'\x1b[19~\x1b[A\r' + char[:1])  # F8, an arrow, a cold Enter and half a character
        eventually(lambda: display.pending)
        assert not calls  # none of those wakes: an Enter in a childless pane does nothing
        os.write(outer, char[1:])
        eventually(lambda: calls)
        assert calls == [(path, 'project_residency', {'action': 'wake', 'agent': 'alpha'})]  # no draft text travels
        slave = attach()
        os.write(outer, b'X\x7f\x1b[200~a\r\nb\x1b]52;c;secret\x07\x03')
        eventually(lambda: display._draft.paste)
        display.publish()
        quiet(slave)  # an unfinished paste is never split across the handover
        os.write(outer, b'\x1b[201~\r')
        # Edited, pasted and stripped of terminal replies; the trailing Enter sends nothing.
        receive(slave, b'\x1b[200~' + char + b'a\nb\x1b[201~')
        display.publish()  # once only
        os.write(outer, b'\x1bW\x03\r')
        receive(slave, b'\x1bW\x03\r')  # after publication every byte is the child's own
        quiet(outer)  # and nothing is echoed over the pane
        assert len(calls) == 1


def test_the_wake_key_inserts_nothing_and_a_published_pane_draws_nothing_of_its_own(tmp_path, monkeypatch):
    with rig(tmp_path, monkeypatch) as (display, outer, attach, calls, path, _):
        os.write(outer, b'\x1b')
        eventually(lambda: display.pending)
        assert not calls  # a lone Escape is held until the next byte tells what it was
        os.write(outer, b'W')
        eventually(lambda: calls)
        assert calls == [(path, 'project_residency', {'action': 'wake', 'agent': 'alpha'})]
        slave = attach()
        size = struct.pack('HHHH', 37, 123, 0, 0)
        fcntl.ioctl(outer, termios.TIOCSWINSZ, size)
        eventually(lambda: fcntl.ioctl(slave, termios.TIOCGWINSZ, bytes(8)) == size)
        display.publish()
        quiet(outer)  # no paste mode, clear or footer of the worker's reaches the pane
        quiet(slave)  # and with no draft there is nothing to paste
        write = os.write

        def short(fd, data):
            return write(fd, data[:2] if fd in (display._master, display._writer) else data)

        monkeypatch.setattr(os, 'write', short)  # partial writes on both sides of the relay
        os.write(outer, b'no echo\r')
        receive(slave, b'no echo\r')
        os.write(slave, b'child\nonly')
        receive(outer, b'child\nonly')
        assert len(calls) == 1


def test_a_handover_is_pending_input_until_one_native_observation_has_seen_it(tmp_path, monkeypatch):
    with rig(tmp_path, monkeypatch) as (display, outer, attach, calls, _, _):
        slave = attach()
        os.write(outer, b'draft')
        eventually(lambda: display.pending)
        idle = dict(state='idle')
        assert display.probe(lambda: idle) == (idle, display.input_epoch, True)  # still a draft
        display.publish()
        receive(slave, b'\x1b[200~draft\x1b[201~')
        epoch = display.input_epoch
        assert display.probe(lambda: idle) == (idle, epoch, True)  # handed over, not yet observed
        assert display.probe(lambda: idle) == (idle, epoch, False)  # the native editor alone says from here on
        assert display.probe(lambda: dict(state='blocked', reason='editor_draft'))[2] is True
        assert not calls


def test_keys_typed_behind_the_sleep_boundary_return_raw_to_the_child_or_wake_the_next_activation(tmp_path, monkeypatch):
    with rig(tmp_path, monkeypatch) as (display, outer, attach, calls, _, _):
        monkeypatch.setattr(worker_tty, 'RECENT_S', 0)
        monkeypatch.setattr(worker_tty, 'WAKE_RETRY_S', 0.01)
        slave = attach()
        display.publish()
        assert display.freeze(0)
        os.write(outer, b'\x1bW\r')
        eventually(lambda: display.pending)
        quiet(slave)  # typed while the child closes: held, not delivered
        display.thaw()  # the close was refused
        receive(slave, b'\x1bW\r')  # raw, in order, once
        assert not calls  # a live child needs no wake
        os.write(outer, b'\x1b[200~text')
        receive(slave, b'\x1b[200~text')
        assert not display.freeze(display.input_epoch)  # a paste still open
        os.write(outer, b'\x1b[201~')
        receive(slave, b'\x1b[201~')
        assert display.freeze(display.input_epoch)
        os.write(outer, b'next\r')
        eventually(lambda: display.pending)
        replies = iter([{'status': 'blocked', 'reason': 'busy'}, {'status': 'accepted'}])

        def request():
            calls.append('wake')
            return next(replies)

        monkeypatch.setattr(display, '_wake_once', request)
        display.detach(sleeping=True)  # the worker confirmed the exit
        receive(outer, worker_tty.RETAIN)  # the last real frame stays: no clear ahead of the next screen
        eventually(lambda: len(calls) == 2)  # busy is not acceptance; the wake is asked for again
        replacement = attach()
        display.publish()
        receive(replacement, b'\x1b[200~next\x1b[201~')  # typed behind the exit: the next activation's draft


def test_a_changed_generation_an_unread_key_or_an_unhanded_draft_refuses_the_sleep(tmp_path, monkeypatch):
    with rig(tmp_path, monkeypatch) as (display, outer, attach, calls, _, _):
        monkeypatch.setattr(worker_tty, 'RECENT_S', 0)
        slave = attach()
        os.write(outer, b'held')
        eventually(lambda: display.pending)
        display.publish()
        receive(slave, b'\x1b[200~held\x1b[201~')  # keys already waiting are drafted, never handed over raw
        judged = display.input_epoch
        os.write(outer, b'k')
        receive(slave, b'k')
        assert not display.freeze(judged)  # the keyboard moved on since the daemon looked
        with display._lock:  # the relay cannot have read it yet
            os.write(outer, b'x')
            assert not display.freeze(display.input_epoch)
        receive(slave, b'x')
        display.probe(lambda: dict(state='idle'))  # the daemon's own observation precedes its sleep
        assert display.freeze(display.input_epoch)
        display.thaw()
        monkeypatch.setattr(worker_tty, 'EOF_S', 0.01)  # no end is coming: the test keeps the child's terminal
        display.detach(sleeping=False)
        replacement = attach()
        os.write(outer, b'\x1b[200~open')
        eventually(lambda: display.pending)
        display.publish()
        assert not display.freeze(display.input_epoch)  # the draft has not reached the editor yet
        quiet(replacement)
        assert not calls


def test_an_exhausted_wake_discards_its_draft_tells_the_pane_and_rearms(tmp_path, monkeypatch):
    with rig(tmp_path, monkeypatch) as (display, outer, attach, calls, _, _):
        monkeypatch.setattr(worker_tty, 'WAKE_RETRY_S', 0.01)

        def offline():
            calls.append('offline')
            raise OSError('daemon unavailable')

        monkeypatch.setattr(display, '_wake_once', offline)
        os.write(outer, b'failed')
        receive(outer, worker_tty.FAILED)  # the one line the worker ever draws of its own
        assert calls == ['offline'] * worker_tty.WAKE_ATTEMPTS and not display.pending
        monkeypatch.delattr(display, '_wake_once')
        os.write(outer, b'retry')
        eventually(lambda: len(calls) == worker_tty.WAKE_ATTEMPTS + 1)
        slave = attach()
        display.publish()
        receive(slave, b'\x1b[200~retry\x1b[201~')


def test_a_late_answer_to_an_old_wake_cannot_touch_a_newer_draft(tmp_path, monkeypatch):
    with rig(tmp_path, monkeypatch) as (display, outer, attach, calls, _, _):
        release = threading.Event()

        def delayed():
            calls.append('wake')
            if len(calls) == 1:
                release.wait(3)
                return {'status': 'blocked'}
            return {'status': 'accepted'}

        monkeypatch.setattr(display, '_wake_once', delayed)
        os.write(outer, b'old')
        eventually(lambda: calls)
        old = display._wake
        slave = attach()  # a demand opened this pane while the old request was still out
        display.publish()
        receive(slave, b'\x1b[200~old\x1b[201~')
        monkeypatch.setattr(worker_tty, 'EOF_S', 0.01)  # no end is coming: the test keeps the child's terminal
        display.detach(sleeping=False)
        os.write(outer, b'fresh')
        eventually(lambda: len(calls) == 2)
        release.set()
        old.join(3)
        quiet(outer)  # the old request was obsolete: nothing was drawn and no draft was dropped
        replacement = attach()
        display.publish()
        receive(replacement, b'\x1b[200~fresh\x1b[201~')


@pytest.mark.parametrize('change', [dict(mount_state='unmounted'), dict(socket_path='relative/ccbd.sock'), dict(project_id='')])
def test_a_lease_that_is_not_a_mounted_daemon_placement_never_contacts_a_daemon(tmp_path, monkeypatch, change):
    with rig(tmp_path, monkeypatch) as (display, outer, _, calls, _, lease):
        record = dict(project_id='proj', mount_state='mounted', ccbd_pid=os.getpid(), generation=3,
                      socket_path='/tmp/ccbd.sock')
        lease.write_text(json.dumps(dict(record, **change)))
        os.write(outer, b'private')
        receive(outer, worker_tty.FAILED)
        assert not calls and not display.pending


def test_without_the_panes_own_input_terminal_the_display_stays_output_only(tmp_path, monkeypatch):
    with rig(tmp_path, monkeypatch, paired=False) as (display, outer, attach, calls, _, _):
        assert display.enabled and not display.interactive and not display.pending
        slave = attach()
        os.write(outer, b'typed\r')
        quiet(slave)  # nothing is read from an input that is not the pane's, so nothing is forwarded
        assert not calls
        display.publish()
        assert display.freeze() and display.thaw() is None
        monkeypatch.setattr(worker_tty, 'EOF_S', 0.01)  # no end is coming: the test keeps the child's terminal
        display.detach(sleeping=False)
        quiet(outer)


class PaneWorker(worker_module.Worker):
    """A worker whose child is a record on a PTY of the real pane terminal: no OMP."""

    def __init__(self, lease, display, attach, *, cold):
        self._attach, self.slave = attach, None
        super().__init__(lease, 'digest', ['omp'], cold=cold, display=display)

    def start(self, argv):
        self.slave = self._attach()
        self.child, self.identity = NS(pid=4242, poll=lambda: None), (4242, 7)


def test_a_daemon_wake_and_publish_hand_the_typeahead_over_and_status_carries_the_keyboard_generation(
        tmp_path, monkeypatch):
    with rig(tmp_path, monkeypatch) as (display, outer, attach, calls, path, lease):
        worker = PaneWorker(lease, display, attach, cold=True)
        idle = dict(state='idle', pid=4242)
        monkeypatch.setattr(worker, 'native', lambda operation, **fields: idle)
        assert _request(worker) == dict(phase='cold', child=None, born=None)
        os.write(outer, b'hello\r\r')  # a prompt and two impatient Enters in a childless pane
        eventually(lambda: calls)
        assert calls == [(path, 'project_residency', {'action': 'wake', 'agent': 'alpha'})]
        assert _request(worker, operation='wake', checkpoint=None) == dict(phase='waking', child=4242, born=7)
        slave = worker.slave
        quiet(slave)  # waking: no key reaches the child
        status = _request(worker)
        assert status['probe'] == dict(idle, interactive=True, input_epoch=1, editor_busy=True)  # the held draft
        assert _request(worker, operation='publish', checkpoint=None, pid=4242) == dict(phase='resident', child=4242, born=7)
        receive(slave, b'\x1b[200~hello\x1b[201~')  # pasted once, without the Enters
        assert _request(worker)['probe'] == dict(idle, interactive=True, input_epoch=1, editor_busy=True)
        assert _request(worker)['probe'] == dict(idle, interactive=True, input_epoch=1, editor_busy=False)
        os.write(outer, b'!\r')
        receive(slave, b'!\r')  # live now: byte for byte
        later = _request(worker)['probe']
        assert later['input_epoch'] > 1 and later['editor_busy'] is False
        assert len(calls) == 1


@pytest.mark.parametrize('probe', [dict(state='idle'), dict(state='blocked', reason='session_not_persisted', ingress_ready=True),
                                   dict(state='blocked', reason='editor_draft')])
def test_an_eager_resident_opens_its_keyboard_once_its_native_editor_is_ready(tmp_path, monkeypatch, probe):
    with rig(tmp_path, monkeypatch) as (display, outer, attach, calls, _, lease):
        worker = PaneWorker(lease, display, attach, cold=False)
        answers = iter([dict(state='blocked', reason='native_busy', pid=4242), dict(probe, pid=4242)])
        monkeypatch.setattr(worker, 'native', lambda operation, **fields: next(answers))
        os.write(outer, b'early\r')  # typed while the editor starts
        eventually(lambda: display.pending)
        worker.hand_over()
        assert not display.published  # a busy editor takes no keyboard
        worker.hand_over()
        assert display.published
        receive(worker.slave, b'\x1b[200~early\x1b[201~')  # pasted once, the Enter stripped
        worker.hand_over()  # published once
        assert not calls


@pytest.mark.parametrize('probe', [dict(state='blocked', reason='native_busy'), dict(state='blocked', reason='unknown_state'),
                                   dict(state='blocked', reason='session_not_persisted', ingress_ready=False)])
def test_an_eager_resident_whose_editor_is_not_ready_keeps_its_keys_as_a_draft(tmp_path, monkeypatch, probe):
    with rig(tmp_path, monkeypatch) as (display, outer, attach, calls, _, lease):
        worker = PaneWorker(lease, display, attach, cold=False)
        monkeypatch.setattr(worker, 'native', lambda operation, **fields: dict(probe, pid=4242))
        os.write(outer, b'early')
        eventually(lambda: display.pending)
        worker.hand_over()
        worker.hand_over()
        assert not display.published
        quiet(worker.slave)
        assert _request(worker)['probe']['editor_busy'] is True


def test_a_sleep_is_refused_while_input_is_newer_than_the_daemon_judged_and_the_same_child_stays(tmp_path, monkeypatch):
    with rig(tmp_path, monkeypatch) as (display, outer, attach, calls, _, lease):
        worker = PaneWorker(lease, display, attach, cold=False)
        ops = []

        def native(operation, **fields):
            ops.append(operation)
            return dict(state='idle', pid=4242)

        monkeypatch.setattr(worker, 'native', native)
        worker.hand_over()
        judged = _request(worker)['probe']['input_epoch']
        os.write(outer, b'x')
        receive(worker.slave, b'x')
        assert _request(worker, operation='sleep', before=dict(BEFORE, pid=4242, input_epoch=judged), born=7,
                        checkpoint=CHECKPOINT) == dict(phase='resident', child=4242, born=7, probe=dict(
                            state='idle', pid=4242, interactive=True, input_epoch=judged + 1, editor_busy=False))
        assert 'residency_exit' not in ops and worker.phase == 'resident' and worker.saved is None


# --- the first repaint of a retained wake ---------------------------------------------------------------------------


def test_a_staged_startup_repaint_reaches_the_pane_of_a_retained_wake_as_one_packet(monkeypatch):
    with slept(monkeypatch, hold=0.5) as (_, outer, child, _):
        restored = child()
        probes = b'\x1b[?2026$p\x1b[?1004$p\x1b[6n'  # the startup's probes: answered while the retained frame stays
        os.write(restored, probes)
        receive(outer, probes)
        steps = [worker_tty.CLEAR_ALL + b'\x1b[?7llogo', b'\x1b[?5522h\x1b]0;omp\x07', b'\x1b[?25l\x1b[?7leditor line',
                 b'notice']  # the clear, then partial repaints with the modes written between them
        started = time.monotonic()
        for step in steps:
            os.write(restored, step)
            time.sleep(0.03)  # staged like the provider's: each written as soon as it is ready
        quiet(outer)  # the retained frame stays while the restored screen is incomplete
        assert packet(outer, 3) == b''.join(steps)  # one packet: every byte, in order, once
        assert time.monotonic() - started >= 0.5
        os.write(restored, worker_tty.CLEAR_ALL + b'again')  # one hold per wake
        assert packet(outer, 0.1) == worker_tty.CLEAR_ALL + b'again'


def test_a_first_launch_and_a_launch_after_an_ended_child_pass_their_repaint_through_as_it_arrives(monkeypatch):
    monkeypatch.setattr(worker_tty, 'WAKE_HOLD_S', 0.5)
    monkeypatch.setattr(worker_tty, 'EOF_S', 0.01)
    with output_pane(monkeypatch) as (display, outer, child, end):
        first = child()
        os.write(first, worker_tty.CLEAR_ALL + b'first launch')  # no frame is retained to keep
        assert packet(outer, 0.1) == worker_tty.CLEAR_ALL + b'first launch'
        end(first)
        display.detach(sleeping=False)  # not a confirmed sleep: the next launch is no retained wake
        second = child()
        os.write(second, worker_tty.CLEAR_ALL + b'next launch')
        assert packet(outer, 0.1) == worker_tty.CLEAR_ALL + b'next launch'


@pytest.mark.parametrize('cut', range(1, len(worker_tty.CLEAR_ALL)))
def test_a_clear_cut_by_a_read_still_begins_the_hold(monkeypatch, cut):
    with slept(monkeypatch, hold=0.25) as (_, outer, child, _):
        restored = child()
        os.write(restored, worker_tty.CLEAR_ALL[:cut])
        time.sleep(0.02)  # read on its own: the clear's beginning waits for the rest
        os.write(restored, worker_tty.CLEAR_ALL[cut:] + b'logo')
        quiet(outer)
        assert packet(outer, 3) == worker_tty.CLEAR_ALL + b'logo'


def test_a_fragment_of_the_clear_that_never_completes_is_let_through_whole_at_its_bound(monkeypatch):
    with slept(monkeypatch, hold=0.3) as (_, outer, child, _):
        restored = child()
        os.write(restored, worker_tty.CLEAR_ALL[:-2])  # the clear's beginning...
        quiet(outer)  # ...kept while the rest may still come
        assert packet(outer, 3) == worker_tty.CLEAR_ALL[:-2]  # ...which never comes: let through alone at the bound
        os.write(restored, worker_tty.CLEAR_ALL[:7])
        time.sleep(0.02)
        os.write(restored, b'Kline')  # an erasure, not a clear after all
        assert packet(outer, 0.1) == worker_tty.CLEAR_ALL[:7] + b'Kline'  # at once, whole and in order
        os.write(restored, worker_tty.CLEAR_ALL + b'late')  # the wake's clear is awaited still
        quiet(outer)
        assert packet(outer, 3) == worker_tty.CLEAR_ALL + b'late'


def test_the_hold_ends_at_its_bound_while_the_provider_keeps_repainting_and_the_next_sleep_arms_another(monkeypatch):
    with slept(monkeypatch, hold=0.2) as (display, outer, child, _):
        restored = child()
        frames = [b'frame %d' % index for index in range(8)]  # an animated logo: a repaint every 30 ms
        started = time.monotonic()
        os.write(restored, worker_tty.CLEAR_ALL + b'logo')
        for frame in frames:
            time.sleep(0.03)
            os.write(restored, frame)
        shown = packet(outer, 3)
        assert time.monotonic() - started >= 0.2 and shown.startswith(worker_tty.CLEAR_ALL + b'logo')
        everything = worker_tty.CLEAR_ALL + b'logo' + b''.join(frames)
        receive(outer, everything[len(shown):])  # past the bound every repaint passes as it arrives: nothing lost, nothing twice
        os.write(restored, worker_tty.CLEAR_ALL + b'again')  # the wake held one repaint
        assert packet(outer, 0.1) == worker_tty.CLEAR_ALL + b'again'
        display.freeze()
        display.detach(sleeping=True)
        receive(outer, worker_tty.RETAIN)
        third = child()
        os.write(third, worker_tty.CLEAR_ALL + b'third')
        quiet(outer)
        assert packet(outer, 3) == worker_tty.CLEAR_ALL + b'third'


def test_an_ended_child_and_a_frozen_boundary_show_what_the_hold_kept_at_once(monkeypatch):
    with slept(monkeypatch, hold=0.5) as (display, outer, child, end):
        restored = child()
        os.write(restored, worker_tty.CLEAR_ALL + b'could not resume')  # kept with the repaint...
        end(restored)  # ...and the child is gone before the hold ends
        assert packet(outer, 0.2) == worker_tty.CLEAR_ALL + b'could not resume'  # its last output shows at once
        display.detach(sleeping=True)
        receive(outer, worker_tty.RETAIN)
        restored = child()
        os.write(restored, worker_tty.CLEAR_ALL + b'before the boundary')
        assert display.freeze()  # what the child wrote before the boundary closes is shown, kept or not
        assert packet(outer, 0.2) == worker_tty.CLEAR_ALL + b'before the boundary'


def test_a_resized_pane_shows_what_the_hold_kept_at_once(monkeypatch):
    monkeypatch.setattr(worker_tty, 'RESIZE_S', 0.01)
    with slept(monkeypatch, hold=0.5) as (display, outer, child, _):
        restored = child()
        os.write(restored, worker_tty.CLEAR_ALL + b'logo')
        eventually(lambda: display._repaint.holding)
        started = time.monotonic()
        fcntl.ioctl(1, termios.TIOCSWINSZ, struct.pack('HHHH', 34, 120, 0, 0))  # the pane no longer shows the frame kept
        receive(outer, worker_tty.CLEAR_ALL + b'logo')
        assert time.monotonic() - started < 0.45


def test_a_repaint_too_large_to_keep_is_let_through_at_once(monkeypatch):
    monkeypatch.setattr(worker_tty, 'HOLD_LIMIT', 4096)
    with slept(monkeypatch, hold=0.5) as (_, outer, child, _):
        restored = child()
        os.write(restored, worker_tty.CLEAR_ALL + b'x' * 8192)
        started = time.monotonic()
        receive(outer, worker_tty.CLEAR_ALL + b'x' * 8192)  # the bound fails open: every byte, in order
        assert time.monotonic() - started < 0.45
        os.write(restored, b'after')
        assert packet(outer, 0.1) == b'after'  # and nothing more is kept


def test_a_clear_that_comes_too_late_for_the_wake_passes_through(monkeypatch):
    with slept(monkeypatch, hold=0.3, arm=0.2) as (_, outer, child, _):
        restored = child()
        time.sleep(0.25)
        os.write(restored, worker_tty.CLEAR_ALL + b'a later /clear')  # not the wake's first repaint
        assert packet(outer, 0.1) == worker_tty.CLEAR_ALL + b'a later /clear'


def test_the_hold_keeps_the_keyboard_live_and_no_key_waits_for_it(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_tty, 'WAKE_HOLD_S', 0.3)
    monkeypatch.setattr(worker_tty, 'RECENT_S', 0)
    with rig(tmp_path, monkeypatch) as (display, outer, attach, _, _, _):
        attach()
        display.publish()
        assert display.freeze(0)
        os.write(outer, b'next\r')  # typed behind the exit
        eventually(lambda: display.pending)
        display.detach(sleeping=True)
        receive(outer, worker_tty.RETAIN)
        restored = attach()
        os.write(restored, worker_tty.CLEAR_ALL + b'logo')  # the restored screen is held back...
        quiet(outer)  # ...while the pane keeps the retained frame
        display.publish()  # the editor is ready meanwhile: the draft is the child's at once
        receive(restored, b'\x1b[200~next\x1b[201~')
        os.write(outer, b'k')
        receive(restored, b'k')  # and so is every later key
        receive(outer, worker_tty.CLEAR_ALL + b'logo')
