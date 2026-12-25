"""Dedicated Linux OMP pane. Only the mounted daemon can operate its private PTY.

``CCB_RESIDENCY`` says how long the pane keeps its native session. ``auto``
starts the OMP child with the pane and may hibernate it once idle; the M5
contract, which ``CCB_OMP_WORKER=1`` still selects. ``ondemand`` starts with no
child at all (``--ondemand``) until the daemon wakes the pane for a queued task.
So does the project's implicit ``auto`` for an Agent no launch ever used
(``--cold``), whose mode stays ``auto``: a session opened before any task holds
no durable history, and a pane that cannot be settled cannot be killed. That
first launch is the pane's own launch command: it restores the exact session the
launch bound with ``--resume``, or starts a fresh one only because the launch
rendered no binding. The daemon judges the binding before the wake; the worker
never chooses a blank session itself.

On a pane terminal the child's own native screen is what the pane shows:
:class:`NativeDisplay` relays it and nothing of the worker's — no phase,
checkpoint or footer — is ever drawn over it. A cooperative sleep keeps the last
real frame; the sidebar alone marks the residency. Where the pane's input is the
same terminal, its keyboard is the worker's to hold as well: in a childless or
sleeping pane the first printable key, or ``ESC W``, asks the mounted daemon for
one official wake through the lease and is kept as a draft; nothing reaches a
child before the daemon publishes it, the draft is pasted into the native editor
once, and only an ``Enter`` after that is the child's own. The worker never sees
a task and never wakes itself. A pipe, a dumb terminal or a pane without a
keyboard gets one banner line and its child's output drained; a childless one
shows that line until its first launch. A pane with a keyboard draws nothing of
the worker's, childless or not.

A worker that replaces a crashed one in the same pane starts the same childless
way whatever the pane's mode: ``--cold`` keeps an ``auto`` pane's mode. It opens
nothing until the daemon wakes it. The checkpoint its predecessor sealed reaches
it only from the authenticated daemon (``import_checkpoint``), into a worker
that is pristine, or again as the very same checkpoint. What its launch bound
the daemon asks of it (``bound``); the status answer carries neither.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys

# ``python -I`` runs this file without its directory on sys.path: the fixed repo lib is its only import root.
LIB = Path(__file__).resolve().parents[2]
if str(LIB) not in sys.path:
    sys.path.insert(0, str(LIB))

from provider_backends.omp.worker_tty import NativeDisplay  # noqa: E402  (fixed repo lib path)

BANNER = 'CCB dedicated OMP worker — native mailbox only'

COLD_FLAG = '--ondemand'
# The same childless start for the implicit ``auto`` of a never-used Agent, which keeps its mode.
COLD_AUTO_FLAG = '--cold'
# Session binding statuses under which a launch binds no native history, so a
# cold worker may open a fresh session. Any other status, a session that cannot
# be read or proven, keeps the Agent's queue pending instead.
COLD_FRESH = frozenset({
    'fresh_no_binding', 'fresh_restore_disabled', 'fresh_agent_mismatch', 'fresh_project_mismatch',
    'fresh_work_dir_mismatch', 'fresh_no_current_session_observation',
})


def cold_fresh(status):
    """Whether a launch with this session binding status may open a cold worker on a fresh session."""
    return status in COLD_FRESH


# The implicit ``auto`` opens a fresh session only on proof that nothing was ever used, never on a
# status that merely says no session can be restored: a mismatch, or a record that cannot be read.
# A launch pairs one of these with that proof (``omp_never_used``: a sidecar the project never wrote,
# or a childless launch that observed no session); a childless pane counts only its own launch never
# having observed a session (``NEVER_OPENED``).
NEVER_USED = frozenset({'fresh_no_binding', 'fresh_no_current_session_observation'})
NEVER_OPENED = 'fresh_no_current_session_observation'


def enabled(spec):
    from provider_backends.residency import policy
    return (sys.platform == 'linux' and getattr(spec, 'provider', '') == 'omp' and policy.mode(spec) in policy.WORKER_MODES
            and spec.name.lower() != 'frontdesk' and str(spec.role).lower() != 'frontdesk'
            and os.getenv('CCB_OMP_EXECUTION_MODE', '').strip().lower() != 'headless')


def signature(spec):
    return hashlib.sha256(json.dumps(spec.to_record(), sort_keys=True).encode()).hexdigest()


def process(pid):
    stat = Path(f'/proc/{int(pid)}/stat').read_text().rsplit(')', 1)[1].split()
    if stat[0] in ('Z', 'X'):
        raise ProcessLookupError
    return int(stat[1]), int(stat[19])


def peer(conn):
    pid, uid, _ = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.getuid() or pid <= 0:
        raise PermissionError
    return pid


def send(conn, data):
    conn.sendall(json.dumps(data).encode() + b'\n')


def receive(conn):
    with conn.makefile('rb') as stream:
        line = stream.readline(32768)
    if not line.endswith(b'\n'):
        raise ValueError('truncated worker frame')
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError('invalid worker frame')
    return value


def endpoint(editor):
    return Path(editor).with_suffix('.worker') / 'control'


def cancel_task(state):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(2)
        conn.connect(str(endpoint(state['draft_guard_socket'])))
        peer(conn)
        send(conn, dict(operation='cancel', actor=state['actor'], launch=state['launch_session_id'],
                        runtime_instance_id=state['runtime_instance_id'], session_id=state['task_native_session_id'],
                        request_id=state['request_anchor']))
        if receive(conn).get('state') != 'abort_requested':
            raise RuntimeError('OMP worker cancellation not confirmed')


class Worker:
    def __init__(self, lease, digest, argv, *, cold=False, display=None):
        self.lease = Path(lease)
        self.digest = digest
        self.actor = os.environ['CCB_CALLER_ACTOR']
        self.launch = os.environ['CCB_SESSION_ID']
        self.editor = os.environ['CCB_OMP_COMPOSER_SOCKET']
        # The launch command exactly as rendered: --resume <bound session>
        # when the launch bound one, otherwise a fresh start. ``resume`` is that
        # session's path, the one fact of its launch the worker answers the daemon for.
        self.command = argv.copy()
        self.argv = argv.copy()
        self.resume = None
        # Whether the launch starts childless (``--cold`` or ``--ondemand``): a fact of the launch the
        # daemon asks for (``bound``), as the phase says it only until the first wake.
        self.cold_launch = cold
        if '--resume' in argv:
            index = argv.index('--resume')
            self.resume = argv[index + 1] if index + 1 < len(argv) else None
            del self.argv[index:index+2]
        self.child = None
        self.identity = (None, None)
        self.saved = None
        # The pane's terminal: the relay of the child's native screen and, on a capable pane, its
        # keyboard; without a capable terminal it only drains the child.
        self.display = NativeDisplay(lease=lease, actor=self.actor) if display is None else display
        self.phase = 'cold' if cold else 'resident'
        if not cold:
            self.start(argv)

    def start(self, argv):
        import fcntl
        import pty
        import secrets
        import termios
        master, slave = pty.openpty()
        self.nonce = secrets.token_hex(32)
        try:
            lines, columns = self.display.size()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', lines, columns, 0, 0))
            self.child = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave,
                                          start_new_session=True,
                                          env=dict(os.environ, CCB_OMP_WORKER_NONCE=self.nonce))
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self.identity = (self.child.pid, process(self.child.pid)[1])
        try:
            self.display.attach(master)  # the relay owns the master from here, its close included
        except BaseException:
            os.close(master)  # not taken: still this worker's to close
            raise

    def native(self, operation, **fields):
        if self.child is None:
            raise ProcessLookupError
        pid, born = self.identity
        if self.child.poll() is not None or process(pid) != (os.getpid(), born):
            raise ProcessLookupError
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(4)
            conn.connect(self.editor)
            if peer(conn) != pid:
                raise PermissionError
            send(conn, dict(operation=operation, actor=self.actor, launch_session_id=self.launch,
                            worker_nonce=self.nonce, **fields))
            result = receive(conn)
            if result.get('pid') != pid:
                raise PermissionError
            return result

    def probe(self):
        """The native observation of the resident child, with the pane's keyboard generation when it has one."""
        if not self.display.interactive:
            return self.native('residency_probe')
        native, epoch, busy = self.display.probe(lambda: self.native('residency_probe'))
        return dict(native, interactive=True, input_epoch=epoch, editor_busy=busy)

    def hand_over(self):
        """A resident the launch started itself opens its keyboard once its native editor is ready to take it.

        Only a pane with a keyboard has anything to open. A mailbox-only pane is never published here:
        the daemon's own ``publish``, on a verified wake, stays its only one.
        """
        if self.phase != 'resident' or not self.display.interactive or self.display.published:
            return
        try:
            probe = self.native('residency_probe')
        except OSError:
            return  # still starting: the next tick looks again
        if not (probe.get('state') == 'idle' or probe.get('ingress_ready') is True
                or probe.get('reason') == 'editor_draft'):
            return
        self.display.publish()

    def handle(self, conn):
        req = receive(conn)
        lease = json.loads(self.lease.read_bytes())
        if (peer(conn) != lease['ccbd_pid'] or lease['mount_state'] != 'mounted'
                or req['actor'] != self.actor or req['launch'] != self.launch):
            raise PermissionError
        op = req['operation']
        if op == 'cancel':
            return self.native('residency_cancel', **{k: req[k] for k in ('session_id', 'runtime_instance_id', 'request_id')})
        if (req['signature'] != self.digest or req['generation'] != lease['generation']
                or req['project_id'] != lease['project_id'] or req['cwd'] != str(Path.cwd())):
            raise PermissionError
        observe = op == 'status'  # whether the answer carries the native observation
        if op == 'sleep' and self.phase == 'resident':
            before = req['before']
            if before['pid'] != self.identity[0] or req['born'] != self.identity[1]:
                raise PermissionError
            self.saved = req['checkpoint']
            if any(self.saved[k] != before[k] for k in ('session_id', 'session_path', 'leaf_id')):
                raise ValueError('checkpoint mismatch')
            self.exiting_instance = before['runtime_instance_id']
            self.phase = 'quiescing'
            # The pane keeps the child's screen as it is now: the shutdown output the exit below
            # brings is held behind the boundary until the worker settles the phase. Input newer
            # than the daemon's last observation, or still on its way, keeps the same child.
            if not self.display.freeze(before.get('input_epoch')):
                self.phase, self.saved, observe = 'resident', None, True
            else:
                result = self.native('residency_exit', **{k: before[k] for k in (
                    'session_id', 'runtime_instance_id', 'leaf_id', 'branch_generation', 'activity_epoch')})
                if result.get('state') == 'blocked':
                    self.phase = 'resident'
                    self.saved = None
                    self.display.thaw()  # the child stays: its held output returns to its screen
                elif result.get('state') == 'exiting':
                    self.child.wait(timeout=10)
                    self.phase = 'hibernated'
                    self.display.detach(sleeping=True)  # confirmed: the last real frame is the pane's display
        elif op == 'wake' and self.phase == 'hibernated':
            if self.saved != req['checkpoint']:
                raise ValueError('wrong checkpoint')
            self.phase = 'waking'
            # The retained frame stays until the restored provider's own screen replaces it.
            self.start([*self.argv, '--resume', self.saved['session_path']])
        elif op == 'wake' and self.phase == 'cold':
            # First launch: the pane's own launch command, exactly as rendered.
            # It restores the session the launch bound with --resume, or starts
            # fresh only because the launch rendered no binding. The daemon
            # judges that binding before it wakes this pane; a cold worker
            # holds no checkpoint, so none may be named here.
            if req['checkpoint'] is not None:
                raise ValueError('wrong checkpoint')
            self.phase = 'waking'
            try:
                self.start(self.command)
            except BaseException:
                self.phase = 'cold'
                raise
        elif op == 'publish' and self.phase == 'waking':
            if self.saved != req['checkpoint'] or self.identity[0] != req['pid']:
                raise ValueError('wrong wake')
            self.phase = 'resident'
            self.saved = None
            self.display.publish()  # the keyboard is the native editor's own from here
        elif op == 'held' and self.phase == 'hibernated':
            # Only the authenticated daemon asks for the checkpoint this worker
            # holds; the status answer never carries it.
            if self.saved is None:
                raise ValueError('no checkpoint held')
        elif op == 'import_checkpoint' and self.phase in ('cold', 'hibernated'):
            # The checkpoint a pane's earlier worker sealed reaches its replacement only from the
            # authenticated daemon, and only into a worker that is pristine: childless, holding
            # nothing. The same checkpoint again changes nothing, so a lost answer is asked over
            # or read back with ``held``; anything else the worker is or holds refuses it.
            if self.phase == 'hibernated':
                if self.saved != req['checkpoint']:
                    raise ValueError('checkpoint conflict')
            else:
                cp = req['checkpoint']
                if self.child is not None or not isinstance(cp, dict) or any(
                        not isinstance(cp.get(key), str) or not cp[key]
                        for key in ('session_id', 'session_path', 'leaf_id')):
                    raise ValueError('worker not pristine')
                self.saved, self.phase = cp, 'hibernated'
        elif op != 'status' and op != 'bound':
            raise ValueError('worker transition denied')
        if op == 'status' and self.phase == 'quiescing':
            # Lost ACK: a live child can only be released by fresh native
            # evidence that the shutdown gate was not left armed.
            probe = self.native('residency_probe')
            if (probe.get('state') == 'idle' and probe.get('runtime_instance_id') == self.exiting_instance
                    and probe.get('session_id') == self.saved['session_id']):
                self.phase = 'resident'
                self.saved = None
                self.display.thaw()
        result = dict(phase=self.phase, child=self.identity[0], born=self.identity[1])
        if op == 'held':
            result['checkpoint'] = self.saved
        if op == 'bound':
            # What the launch bound with --resume, and whether it started childless, for the
            # authenticated daemon alone as the status answer never carries them. No transition:
            # asked of any phase.
            result.update(resume=self.resume, cold=self.cold_launch)
        if observe and self.phase in ('resident', 'waking'):
            result['probe'] = self.probe()
        return result

    def settle_exit(self):
        """The child ended: settle the phase it leaves behind, or end the worker."""
        if self.phase in ('quiescing', 'waking') and self.saved:
            # Only the cooperative close drops the output the boundary holds; a wake's child
            # that ended on its own has shown whatever it wrote.
            sleeping = self.phase == 'quiescing'
            self.phase = 'hibernated'
            self.display.detach(sleeping=sleeping)
        elif self.phase == 'waking':
            # A first launch ended before it was published. Nothing is bound,
            # so the next demand opens the launch command again.
            self.display.detach(sleeping=False)
            self.phase, self.identity = 'cold', (None, None)
        elif self.phase not in ('hibernated', 'cold'):
            raise SystemExit('OMP worker child exited unexpectedly')

    def serve(self, server):
        while True:
            if self.child is not None and self.child.poll() is not None:
                self.settle_exit()
            else:
                self.hand_over()
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            with conn:
                conn.settimeout(2)
                try:
                    result = self.handle(conn)
                except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
                    result = {'error': type(exc).__name__}
                try:
                    send(conn, result)
                except OSError:
                    pass  # A replacement daemon can query the committed phase.


def arguments(argv):
    """``(lease, digest, command, cold, mode)`` of ``worker.py <lease> <signature> [--ondemand|--cold] <command>``."""
    if len(argv) > 3 and argv[2] == COLD_FLAG:
        return argv[0], argv[1], argv[3:], True, 'ondemand'
    if len(argv) > 3 and argv[2] == COLD_AUTO_FLAG:
        return argv[0], argv[1], argv[3:], True, 'auto'
    return argv[0], argv[1], argv[2:], False, 'auto'


def main():
    import signal
    def stop(*_):
        raise SystemExit
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, stop)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    path = endpoint(os.environ['CCB_OMP_COMPOSER_SOCKET'])
    path.parent.mkdir(mode=0o700)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        server.listen(4)
        server.settimeout(1)
        lease, digest, command, cold, _mode = arguments(sys.argv[1:])
        display = NativeDisplay(lease=lease, actor=os.environ['CCB_CALLER_ACTOR'])
        if not display.interactive and (cold or not display.enabled):
            # A pipe, a dumb terminal or a display-only pane keeps this one line while childless; a
            # pane with a keyboard shows nothing of the worker's, ever.
            print(BANNER, flush=True)
            display.banner()
        display.start()  # from here the pane's keys are the worker's to hold, never echoed over a frame
        worker = Worker(lease, digest, command, cold=cold, display=display)
        try:
            worker.serve(server)
        finally:
            if worker.child is not None and worker.child.poll() is None:
                worker.child.terminate()
            display.close()
            path.unlink(missing_ok=True)
            path.parent.rmdir()


if __name__ == '__main__':
    main()
