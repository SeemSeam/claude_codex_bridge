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
A pane terminal shows the worker's own phase through the shared status renderer
(``provider_backends.residency.pane``); a pipe or a dumb terminal gets one banner
line instead. The worker never sees a task, so it reports its phase and the
checkpoint it holds, and nothing about busy or outcomes.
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
    def __init__(self, lease, digest, argv, *, cold=False, pane=None):
        self.lease = Path(lease)
        self.digest = digest
        self.actor = os.environ['CCB_CALLER_ACTOR']
        self.launch = os.environ['CCB_SESSION_ID']
        self.editor = os.environ['CCB_OMP_COMPOSER_SOCKET']
        # The launch command exactly as rendered: --resume <bound session>
        # when the launch bound one, otherwise a fresh start.
        self.command = argv.copy()
        self.argv = argv.copy()
        if '--resume' in argv:
            index = argv.index('--resume')
            del self.argv[index:index+2]
        self.child = None
        self.identity = (None, None)
        self.saved = None
        self.pane = pane
        self.phase = 'cold' if cold else 'resident'
        if not cold:
            self.start(argv)

    def start(self, argv):
        import pty
        import secrets
        import termios
        import threading
        master, slave = pty.openpty()
        self.nonce = secrets.token_hex(32)
        try:
            import fcntl
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 40, 120, 0, 0))
            self.child = subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave,
                                          start_new_session=True,
                                          env=dict(os.environ, CCB_OMP_WORKER_NONCE=self.nonce))
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        threading.Thread(target=self.drain, args=(master,), daemon=True).start()
        self.identity = (self.child.pid, process(self.child.pid)[1])

    @staticmethod
    def drain(master):
        try:
            while os.read(master, 65536):
                pass
        except OSError:
            pass  # Linux PTY EOF is EIO.
        finally:
            os.close(master)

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
        if op == 'sleep' and self.phase == 'resident':
            before = req['before']
            if before['pid'] != self.identity[0] or req['born'] != self.identity[1]:
                raise PermissionError
            self.saved = req['checkpoint']
            if any(self.saved[k] != before[k] for k in ('session_id', 'session_path', 'leaf_id')):
                raise ValueError('checkpoint mismatch')
            self.exiting_instance = before['runtime_instance_id']
            self.phase = 'quiescing'
            self.show()  # the exit below can block for seconds; the pane learns the phase first
            result = self.native('residency_exit', **{k: before[k] for k in (
                'session_id', 'runtime_instance_id', 'leaf_id', 'branch_generation', 'activity_epoch')})
            if result.get('state') == 'blocked':
                self.phase = 'resident'
                self.saved = None
            elif result.get('state') == 'exiting':
                self.child.wait(timeout=10)
                self.phase = 'hibernated'
        elif op == 'wake' and self.phase == 'hibernated':
            if self.saved != req['checkpoint']:
                raise ValueError('wrong checkpoint')
            self.phase = 'waking'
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
        elif op == 'held' and self.phase == 'hibernated':
            # Only the authenticated daemon asks for the checkpoint this worker
            # holds; the status answer never carries it.
            if self.saved is None:
                raise ValueError('no checkpoint held')
        elif op != 'status':
            raise ValueError('worker transition denied')
        if op == 'status' and self.phase == 'quiescing':
            # Lost ACK: a live child can only be released by fresh native
            # evidence that the shutdown gate was not left armed.
            probe = self.native('residency_probe')
            if (probe.get('state') == 'idle' and probe.get('runtime_instance_id') == self.exiting_instance
                    and probe.get('session_id') == self.saved['session_id']):
                self.phase = 'resident'
                self.saved = None
        result = dict(phase=self.phase, child=self.identity[0], born=self.identity[1])
        if op == 'held':
            result['checkpoint'] = self.saved
        if op == 'status' and self.phase in ('resident', 'waking'):
            result['probe'] = self.native('residency_probe')
        return result

    def settle_exit(self):
        """The child ended: settle the phase it leaves behind, or end the worker."""
        if self.phase in ('quiescing', 'waking') and self.saved:
            self.phase = 'hibernated'
        elif self.phase == 'waking':
            # A first launch ended before it was published. Nothing is bound,
            # so the next demand opens the launch command again.
            self.phase, self.identity = 'cold', (None, None)
        elif self.phase not in ('hibernated', 'cold'):
            raise SystemExit('OMP worker child exited unexpectedly')

    def show(self):
        """Report the worker's own state to the pane: its phase and the checkpoint it holds.

        Nothing here probes or infers the native session: this worker never sees a
        task, so busy and the last outcome stay unknown.
        """
        if self.pane is None:
            return
        # Only a first launch without --resume is known to hold no checkpoint and to open a fresh
        # session; a resident worker tracks none, and a bound session is the daemon's to judge.
        fresh = self.phase in ('cold', 'waking') and '--resume' not in self.command
        saved = True if self.saved else (False if fresh else None)
        self.pane.update(self.phase, saved=saved)

    def serve(self, server):
        while True:
            if self.child is not None and self.child.poll() is not None:
                self.settle_exit()
            self.show()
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


def status_pane(actor, mode):
    """The shared status renderer of a pane terminal, or None once the banner went to a pipe or a dumb terminal."""
    if not sys.stdout.isatty() or os.environ.get('TERM', '').strip().lower() in ('', 'dumb'):
        print(BANNER, flush=True)
        return None
    from provider_backends.residency.pane import WorkerPane
    pane = WorkerPane(actor, 'omp', mode)
    if not pane.enabled:  # a terminal the renderer cannot write to, such as a non-UTF-8 locale
        print(BANNER, flush=True)
        return None
    return pane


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
        lease, digest, command, cold, mode = arguments(sys.argv[1:])
        worker = Worker(lease, digest, command, cold=cold, pane=status_pane(os.environ['CCB_CALLER_ACTOR'], mode))
        try:
            worker.serve(server)
        finally:
            if worker.child is not None and worker.child.poll() is None:
                worker.child.terminate()
            path.unlink(missing_ok=True)
            path.parent.rmdir()


if __name__ == '__main__':
    main()
