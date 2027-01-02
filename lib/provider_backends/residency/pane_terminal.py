"""A CCB terminal that stays in the pane when its provider process exits."""
from __future__ import annotations

import argparse
import fcntl
from contextlib import suppress
import os
from pathlib import Path
import pty
import shlex
import signal
import socket
import struct
import subprocess
import sys
import termios
from time import monotonic, sleep
from uuid import uuid4

if __package__ in {None, ''}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from provider_backends.residency import frontend_editor, transport, wake_receipt
from provider_backends.residency.native_pane import NativeConflict
from provider_backends.residency.pi_tty import NativeTerminal
from provider_backends.residency.supervisor import listen, read_lease
from terminal_runtime.retained_frame import read_record, repaint


TERMINAL_SOCKET = 'terminal.sock'
ADMIT = 'admit_human_input'
_TTY_SHIM = 'import fcntl, os, sys, termios\nfcntl.ioctl(0, termios.TIOCSCTTY, 0)\n'
_CONTROLLING_TTY = _TTY_SHIM + 'os.execvp(sys.argv[1], sys.argv[1:])\n'
# The same shim held before execvp on a pipe fd passed as argv[1]. Only the
# relay's single release byte reaches execvp; EOF (relay lost) or anything
# else exits first, so no provider runs without ccbd's durable child receipt.
_CONTROLLING_TTY_GATED = _TTY_SHIM + (
    'gate = int(sys.argv[1])\n'
    'del sys.argv[1]\n'
    'if os.read(gate, 1) != b"1":\n'
    '    os._exit(125)\n'
    'os.close(gate)\n'
    'os.execvp(sys.argv[1], sys.argv[1:])\n')


class WakeGate:
    """Holds a spawned provider before its exec on a pipe only this relay can release.

    The child keeps the read end and the relay the write end, so the relay's
    death is an EOF the child must exit on. ``release`` is the single action
    that lets the provider run; ``abort`` guarantees it never does.
    """

    def __init__(self):
        self.read_fd, self._write_fd = os.pipe()
        self.child = None

    def adopt(self, child):
        self.child = child
        os.close(self.read_fd)
        self.read_fd = None

    def identity(self):
        return wake_receipt.child_identity(self.child.pid)

    def release(self):
        os.write(self._write_fd, b'1')
        self._close()

    def abort(self):
        try:
            if self.child is not None and self.child.poll() is None:
                with suppress(ProcessLookupError):
                    os.killpg(self.child.pid, signal.SIGKILL)
                self.child.wait(timeout=2)
        finally:
            self._close()

    def _close(self):
        for name in ('read_fd', '_write_fd'):
            if getattr(self, name) is not None:
                os.close(getattr(self, name))
                setattr(self, name, None)


def terminal_command(command, *, editor, lease, record, actor, project, launch, waking=False, parked=False,
                     omp_collab=False, frontend=None):
    args = [sys.executable, '-I', str(Path(__file__)), '--editor', str(editor),
            '--lease', str(lease), '--record', str(record), '--actor', actor,
            '--project', project, '--launch', launch]
    if frontend:
        args.extend(('--frontend', frontend))
    if omp_collab:
        args.append('--omp-collab')
    if waking:
        args.append('--waking')
    if parked:
        args.append('--parked')
    return 'exec ' + shlex.join([*args, '--', command])


def terminal_socket(editor):
    return Path(editor).with_name(TERMINAL_SOCKET)


class PaneTerminal:
    def __init__(self, options):
        self.options = options
        self.terminal = NativeTerminal(dict(actor=options.actor, project_id=options.project,
                                            lease=options.lease, wake_on_input=True,
                                            retain_draft_on_failed_wake=True,
                                            observe_title=options.frontend == 'codex'))
        if not self.terminal.enabled:
            raise ValueError('native_terminal_unavailable')
        self.child = None
        self.editor_digest = frontend_editor.EMPTY
        self.generation = None
        self.phase = 'parked' if options.parked else 'waking' if options.waking else 'resident'

    def start(self, command, gate=None):
        master, slave = pty.openpty()
        try:
            columns, lines = os.get_terminal_size(0)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', lines, columns, 0, 0))
            env = None
            if self.options.frontend:
                self.generation = uuid4().hex
                env = frontend_editor.editor_env(self.options.editor)
                env['CCB_NATIVE_FRONTEND_GENERATION'] = self.generation
            self.editor_digest = frontend_editor.EMPTY
            shim, extra, fds = _CONTROLLING_TTY, [], {}
            if gate is not None:
                shim, extra, fds = _CONTROLLING_TTY_GATED, [str(gate.read_fd)], {'pass_fds': (gate.read_fd,)}
            self.child = subprocess.Popen(
                [sys.executable, '-I', '-c', shim, *extra, '/bin/sh', '-c', command],
                stdin=slave, stdout=slave, stderr=slave, start_new_session=True, env=env, **fds,
            )
            if gate is not None:
                gate.adopt(self.child)
            self.terminal.attach(master)
        except BaseException:
            os.close(master)
            # A provider spawned by a start that then failed never outlives it.
            self._discard_child()
            raise
        finally:
            os.close(slave)
        if self.phase == 'resident':
            self.terminal.publish()

    def _discard_child(self):
        """Kill and reap the spawned child, then forget it; the relay stays as it was."""
        if self.child is not None and self.child.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(self.child.pid, signal.SIGKILL)
            self.child.wait(timeout=2)
        self.child = None

    def run(self) -> int:
        with listen(terminal_socket(self.options.editor)) as server:
            server.settimeout(.12)
            try:
                if self.phase == 'parked':
                    self.terminal.start()
                    self.restore_frame()
                else:
                    # An unattended --waking start is not gated and records no
                    # ownership; recovery fences a record left by it.
                    self.start(self.options.command)
                while True:
                    code = self.settle()
                    if code is not None:
                        return code
                    try:
                        conn, _ = server.accept()
                    except TimeoutError:
                        continue
                    with conn:
                        conn.settimeout(4)
                        try:
                            self.handle(conn)
                        except (OSError, ValueError, RuntimeError, KeyError):
                            try:
                                transport.send(conn, {'error': 'pane_terminal_request_failed'})
                            except OSError:
                                pass
            finally:
                self.close()

    def settle(self):
        code = self.child.poll() if self.child is not None else None
        if code is None:
            return None
        self.child = None
        if self.phase == 'resident':
            self.terminal.drain_exit()
            return code if code >= 0 else 128 - code
        self.terminal.detach(preserve_draft=True)
        if self.phase == 'quiescing' and code == 0:
            self.phase = 'parked'
        else:
            self.phase = 'wake_failed' if self.phase == 'waking' else 'exit_failed'
        return None

    def handle(self, conn):
        lease = read_lease(self.options.lease)
        if (transport.peer(conn) != lease['ccbd_pid'] or lease.get('project_id') != self.options.project
                or lease.get('mount_state') != 'mounted'):
            raise PermissionError('lease_conflict')
        request = transport.receive(conn)
        if request.get('actor') != self.options.actor or request.get('launch') != self.options.launch:
            raise PermissionError('session_conflict')
        operation = request['operation']
        if operation == 'status':
            transport.send(conn, dict(phase=self.phase, input_epoch=self.terminal.input_epoch,
                                      input_quiet=self.terminal.input_quiet, pending_input=self.terminal.pending,
                                      frame_ready=self.terminal.frame_ready, generation=self.generation,
                                      child_title=self.terminal.child_title, barrier=wake_receipt.BARRIER,
                                      child=self.child.pid if self.child else None,
                                      human_input_supported=True, human_input_admitted=self.terminal.admitted))
        elif operation == 'sleep':
            self.sleep(conn, request)
        elif operation == 'wake' and self.phase == 'parked' and self.child is None:
            self.start(request['command'])
            self.phase = 'waking'
            transport.send(conn, {'phase': self.phase})
        elif operation == wake_receipt.PREPARE and self.phase == 'parked' and self.child is None:
            self.prepare_wake(conn, request)
        elif operation == 'publish' and self.phase in {'waking', 'resident'}:
            self.publish(conn, request['native'])
        elif operation == ADMIT and self.phase in {'waking', 'resident'}:
            self.admit_human_input(conn, request)
        elif operation == 'repaint' and self.phase == 'wake_failed':
            self.restore_frame()
            self.phase = 'parked'
            transport.send(conn, {'phase': self.phase})
        else:
            transport.send(conn, {'error': 'pane_terminal_phase_conflict'})

    def admit_human_input(self, conn, request):
        """Open the keyboard to the child the daemon probed, before any publication.

        Invariant: ``handle`` authenticated the lease, actor and launch. The request names this relay's
        live child, its generation and the editor process the daemon probed, which must belong to the
        child's process tree; the terminal then admits under its own lock at the probed input epoch. From
        then on only the keys the human presses reach the child and the draft held so far waits for the
        publication. No editor is opened and nothing is answered, approved or submitted here.
        """
        native, epoch = request.get('native'), request.get('input_epoch')
        pid = native.get('pid') if isinstance(native, dict) else None
        try:
            editor = type(pid) is int and pid > 0 and self.owns(pid)
            child = wake_receipt.child_identity(self.child.pid) if editor else None
        except (ProcessLookupError, NativeConflict):
            editor, child = False, None
        if not editor or request.get('child') != self.child.pid or request.get('generation') != self.generation:
            transport.send(conn, {'error': 'editor_unknown'})
        elif type(epoch) is not int or not self.terminal.admit_input(input_epoch=epoch):
            transport.send(conn, {'error': 'input_active'})
        else:
            transport.send(conn, dict(admitted=True, phase=self.phase, generation=self.generation, child=child,
                                      input_epoch=self.terminal.input_epoch))

    def prepare_wake(self, conn, request):
        """Hold the provider behind a ``WakeGate`` until ccbd commits on this connection.

        Invariant: the child is released only after the commit message naming
        the same token arrives here. A lost connection, a timeout or any other
        answer aborts it before it could exec anything.
        """
        token = request.get('token')
        if not isinstance(token, str) or not token:
            raise ValueError('wake_token_invalid')
        gate = WakeGate()
        try:
            self.start(request['command'], gate=gate)
            self.phase = 'waking'
            transport.send(conn, {'phase': self.phase, 'barrier': wake_receipt.BARRIER, 'token': token,
                                  'generation': self.generation,
                                  'relay': wake_receipt.relay_identity(os.getpid()), 'child': gate.identity()})
            try:
                committed = transport.receive(conn) == dict(
                    operation=wake_receipt.COMMIT, actor=self.options.actor, launch=self.options.launch, token=token)
            except (OSError, ValueError):
                committed = False
            if not committed:
                gate.abort()
                self.settle()
                transport.send(conn, {'error': 'wake_not_committed'})
                return
        except BaseException:
            # Nothing short of the matching commit may leave this child alive.
            gate.abort()
            raise
        gate.release()
        transport.send(conn, {'phase': self.phase, 'barrier': wake_receipt.BARRIER, 'token': token,
                              'committed': True})

    def restore_frame(self):
        frame = read_record(Path(self.options.record))['frame']
        self.terminal.restore_frame(repaint(frame, size=os.get_terminal_size(0)).encode())

    def sleep(self, conn, request):
        native = request['native']
        if self.phase != 'resident' or not self.terminal.freeze(input_epoch=request['input_epoch']):
            transport.send(conn, {'state': 'blocked', 'reason': 'input_active', 'instance': native['instance']})
            return
        allowed = False
        try:
            transport.send(conn, {'state': 'frozen'})
            allowed = transport.receive(conn) == {'commit': True}
        finally:
            if not allowed:
                self.terminal.thaw()
        if not allowed:
            return
        # From the time the native request is sent only an authenticated
        # refusal may reopen input. A lost response can precede a real exit.
        self.phase = 'quiescing'
        result = (self.frontend_exit(native) if self.options.frontend
                  else self.native('interactive_exit', native))
        if result['state'] == 'blocked':
            self.phase = 'resident'
            self.terminal.thaw()
        transport.send(conn, result)

    def publish(self, conn, native):
        if self.phase == 'resident':
            transport.send(conn, {'state': 'published'})
            return

        def install(text):
            reply = self.native('interactive_install_draft', native, draft=text)
            return reply['state'] == 'draft_installed'

        if self.options.frontend:
            published = self.terminal.publish_frontend_draft(lambda draft: self.frontend_install(native, draft))
        else:
            published = self.terminal.publish_draft(install)
        if published:
            self.phase = 'resident'
        transport.send(conn, {'state': 'published' if published else 'pending'})

    def frontend_edit(self, native, **request):
        endpoint = Path(self.options.editor)
        owner = None
        try:
            with listen(endpoint) as server:
                owner = endpoint.lstat()
                server.settimeout(2)
                if not self.terminal.control_input(b'\x07'):
                    return {}
                with server.accept()[0] as conn:
                    conn.settimeout(2)
                    pid = transport.peer(conn)
                    if not self.owns(pid) or not self.has_parent(pid, native['pid']):
                        return {}
                    transport.send(conn, request)
                    result = transport.receive(conn, limit=4096)
                # The CLI restores its own editor after the helper returns.
                deadline = monotonic() + 1.0
                while monotonic() < deadline and self.in_process_tree(pid):
                    sleep(.02)
                return result if not self.in_process_tree(pid) else {}
        except (OSError, ValueError):
            return {}
        finally:
            # A live endpoint belongs to this bounded reservation only.
            if owner:
                with suppress(FileNotFoundError):
                    current = endpoint.lstat()
                    if (current.st_dev, current.st_ino) == (owner.st_dev, owner.st_ino):
                        endpoint.unlink()

    @staticmethod
    def has_parent(pid, ancestor):
        for _ in range(8):
            if pid == ancestor:
                return True
            pid, _ = transport.process(pid)
            if pid <= 1:
                return False
        return False

    def in_process_tree(self, pid):
        try:
            return self.owns(pid)
        except ProcessLookupError:
            return False

    def frontend_exit(self, native):
        instance = native['instance']
        result = self.frontend_edit(native)
        if result.get('state') != 'observed' or not result.get('empty'):
            reason = 'editor_draft' if result.get('empty') is False else 'editor_unavailable'
            return {'state': 'blocked', 'instance': instance, 'reason': reason}
        # No terminal input crosses this boundary. The native editor is now
        # proved empty and the daemon checked this exact provider's idle turn.
        if not self.terminal.control_input(b'\x04'):
            return {'state': 'blocked', 'instance': instance, 'reason': 'editor_unavailable'}
        try:
            self.child.wait(timeout=.5)
        except subprocess.TimeoutExpired:
            # Claude can request a second quit key. Codex can still be
            # restoring terminal input after the external editor exits.
            self.terminal.control_input(b'\x04')
        return {'state': 'exiting', 'instance': instance}

    def frontend_install(self, native, draft):
        if not draft and self.editor_digest == frontend_editor.EMPTY:
            return True
        result = self.frontend_edit(native, expected=self.editor_digest, draft=draft)
        if result.get('state') != 'updated':
            return False
        self.editor_digest = result['digest']
        return True

    def native(self, operation, fields, **payload):
        if self.child is None:
            raise ProcessLookupError('pane_child_missing')
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(2)
            conn.connect(self.options.editor)
            pid = transport.peer(conn)
            if not self.owns(pid):
                raise PermissionError('pane_process_unknown')
            if self.options.omp_collab:
                return self.omp_native(conn, operation, fields, **payload)
            if pid != fields['pid']:
                raise PermissionError('pane_process_unknown')
            transport.send(conn, dict(fields, operation=operation, actor=self.options.actor,
                                      launch=self.options.launch, **payload))
            result = transport.receive(conn, limit=16384)
        if result.get('pid') != pid or result.get('instance') != fields['instance']:
            raise PermissionError('native_unknown')
        return result

    def omp_native(self, conn, operation, fields, **payload):
        # The Collab wrapper serializes both requests with Mobile admission.
        # It must belong to the child tree and the reply must name the probed editor.
        if not self.owns(fields['pid']):
            raise PermissionError('pane_process_unknown')
        identity = dict(actor=self.options.actor, launch_session_id=self.options.launch)
        snapshot = {key: value for key, value in fields.items() if key not in {'pid', 'instance'}}
        transport.send(conn, dict(operation=operation, runtime_instance_id=fields['instance'],
                                  **identity, **snapshot, **payload))
        envelope = transport.receive(conn, limit=16384)
        result = envelope.get('result')
        if (any(envelope.get(key) != value for key, value in identity.items())
                or not isinstance(result, dict) or result.get('runtime_instance_id') != fields['instance']
                or (result.get('pid') != fields['pid'] and result.get('reason') != 'collab_pending')):
            raise PermissionError('native_unknown')
        return {**result, 'instance': result['runtime_instance_id']}

    def owns(self, pid):
        for _ in range(8):
            if pid == self.child.pid:
                return True
            pid, _ = transport.process(pid)
            if pid == os.getpid() or pid <= 1:
                break
        return False

    def close(self):
        self.terminal.close()
        if self.child is not None and self.child.poll() is None:
            try:
                os.killpg(self.child.pid, signal.SIGHUP)
                self.child.wait(timeout=1)
            except ProcessLookupError:
                pass
            except subprocess.TimeoutExpired:
                os.killpg(self.child.pid, signal.SIGKILL)
                self.child.wait(timeout=1)


def _stop(signum, _frame):
    raise SystemExit(128 + signum)


def main():
    parser = argparse.ArgumentParser()
    for field in ('editor', 'lease', 'record', 'actor', 'project', 'launch'):
        parser.add_argument('--' + field, required=True)
    parser.add_argument('--omp-collab', action='store_true')
    parser.add_argument('--frontend', choices=('claude', 'codex'))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--waking', action='store_true')
    mode.add_argument('--parked', action='store_true')
    parser.add_argument('command')
    options = parser.parse_args()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGHUP, _stop)
    try:
        return PaneTerminal(options).run()
    except (OSError, ValueError, RuntimeError):
        return 1


if __name__ == '__main__':
    sys.exit(main())
