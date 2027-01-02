"""Authenticate a provider-owned Unix editor endpoint against the tmux pane."""
from __future__ import annotations

from errno import ECONNREFUSED
import hashlib
import os
from pathlib import Path
import socket
import stat
import subprocess
import tempfile
from time import monotonic, sleep

from provider_backends.residency import recovery_goal, transport, wake_receipt
from provider_backends.residency.native_pane import NativeConflict, NativePane, _require
from provider_backends.residency.pane_terminal import ADMIT, terminal_command, terminal_socket
from resource_usage.linux import LinuxSource


def _private_directory(directory: Path) -> None:
    info = directory.lstat()
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
             'residency_socket_owner')


def control_socket(runtime_dir: Path, launch_id: str, provider: str) -> Path:
    token = hashlib.sha256(f'{runtime_dir.resolve()}:{launch_id}'.encode()).hexdigest()[:20]
    directory = f'ccb-{provider}-{os.getuid()}-{token}'
    endpoint = Path(tempfile.gettempdir()) / directory / 'residency.sock'
    if len(os.fsencode(endpoint)) >= 108:
        endpoint = Path('/tmp') / directory / 'residency.sock'
    endpoint.parent.mkdir(mode=0o700, exist_ok=True)
    _private_directory(endpoint.parent)
    return endpoint


class LocalEditorPane(NativePane):
    def __init__(self, runtime, launch, layout, *, session_directory=True):
        super().__init__(runtime, launch, layout, session_directory=session_directory)
        self.layout = layout
        self.uses_pane_terminal = launch.get(f'{runtime.provider}_pane_terminal') is True

    def _observe_editor(self, operation):
        terminal = self.terminal_status() if self.uses_pane_terminal else None
        result, ancestry = self._request(operation)
        return result, ancestry, self._input_state(terminal)

    @staticmethod
    def _input_state(terminal):
        if not terminal:
            return {}
        return dict(terminal_input_epoch=terminal['input_epoch'], terminal_input_quiet=terminal['input_quiet'])

    def _exit_editor(self, ancestry, *, commit, terminal_input_epoch, native):
        if self.uses_pane_terminal:
            with self._terminal_connection() as conn:
                _require(transport.peer(conn) == ancestry[-1][0], 'pane_process_unknown')
                self._terminal_send(conn, 'sleep', input_epoch=terminal_input_epoch,
                                    native={**native, 'pid': ancestry[0][0]})
                result = self._terminal_receive(conn)
                if result.get('state') == 'frozen':
                    commit()
                    transport.send(conn, {'commit': True})
                    result = self._terminal_receive(conn)
        else:
            result, _ = self._request('interactive_exit', expected=ancestry, commit=commit, **native)
        return {**result, 'runtime_instance_id': result['instance']}

    def _terminal_connection(self):
        root, dead, _, _ = self.pane()
        _require(not dead, 'pane_conflict')
        _private_directory(self.editor.parent)
        conn = socket.socket(socket.AF_UNIX)
        try:
            conn.settimeout(5)
            conn.connect(str(terminal_socket(self.editor)))
            _require(transport.peer(conn) == root, 'pane_process_unknown')
            return conn
        except BaseException:
            conn.close()
            raise

    def _terminal_send(self, conn, operation, **fields):
        transport.send(conn, dict(operation=operation, actor=self.runtime.agent_name,
                                  launch=self.launch['ccb_session_id'], **fields))

    @staticmethod
    def _terminal_receive(conn):
        result = transport.receive(conn, limit=16384)
        _require('error' not in result, result.get('error'))
        return result

    def terminal_call(self, operation, **fields):
        with self._terminal_connection() as conn:
            self._terminal_send(conn, operation, **fields)
            return self._terminal_receive(conn)

    def terminal_status(self):
        return self.terminal_call('status')

    def publish_wake(self, probe):
        native = dict(pid=probe['pid'], **self._editor_identity(probe))
        return self.terminal_call('publish', native=native)['state'] == 'published'

    def admit_human_input(self, probe) -> bool:
        """Ask the relay to open the keyboard to the child the daemon probed, before publication.

        Invariant: the relay authenticates the mounted lease, actor and launch and admits only its live
        child of the probed generation at the probed input epoch, with no input boundary unresolved.
        ``True`` once admitted or already admitted: from then on only the keys the human presses reach
        the child and the draft held so far waits for the normal publication. ``False`` when input moved
        since the probe or the relay refused; the daemon probes again and never publishes instead. A
        relay without the capability, or of another generation than the probe's, refuses with a reason.
        """
        _require(self.uses_pane_terminal, 'human_input_unsupported')
        pid, epoch, instance = probe['pid'], probe['terminal_input_epoch'], probe['runtime_instance_id']
        _require(type(pid) is int and pid > 0 and type(epoch) is int, 'editor_unavailable')
        terminal = self.terminal_status()
        _require(terminal.get('human_input_supported') is True, 'human_input_unsupported')
        if self.runtime.provider == 'codex':
            # The handoff belongs to the actual waking child of a nonempty generation,
            # the ones the daemon probed, whether or not the relay already admitted.
            _require(type(terminal.get('child')) is int and terminal['child'] == pid
                     and isinstance(terminal['generation'], str) and terminal['generation']
                     and terminal['generation'] == instance, 'generation_changed')
        else:
            _require(type(terminal.get('child')) is int and (terminal['generation'] is None
                     or terminal['generation'] == instance), 'generation_changed')
        if terminal.get('human_input_admitted') is True:
            return True
        if terminal['input_epoch'] != epoch:
            return False
        with self._terminal_connection() as conn:
            self._terminal_send(conn, ADMIT, native=dict(instance=instance, pid=pid), child=terminal['child'],
                                generation=terminal['generation'], input_epoch=epoch)
            answer = transport.receive(conn, limit=16384)
        if 'error' in answer:
            return False
        _require(answer.get('admitted') is True and list(answer.get('child') or ())[:1] == [terminal['child']]
                 and answer.get('generation') == terminal['generation'] and answer.get('input_epoch') == epoch,
                 'native_unknown')
        return True

    @property
    def wake_barrier(self):
        """Only a terminal-backed Codex without a managed app-server is admitted to
        the gated wake. Every other route keeps the unrecorded legacy wake and
        an interrupted one stays fenced."""
        return (self.runtime.provider == 'codex' and self.uses_pane_terminal
                and self.launch.get('codex_native_app_server') is not True)

    def wake_terminal(self, saved, *, persist=None):
        """Wake the parked relay; with ``persist`` the daemon's durable callback owns every record write.

        Invariant: the gated path writes nothing before its versioned intent and
        the legacy path writes its unversioned ``waking`` record, through
        ``persist(None)``, before any provider can start. A failed negotiation
        leaves the record untouched. Only the barrier-capable Codex route may
        spend the operator's one-shot recovery grant, before anything is
        persisted, and that wake alone resumes with goals disabled. A wake
        running inside ``recovery_goal.withheld`` never spends it: a grant
        addressed to that very wake refuses it, whole, for the wake it names.
        """
        _require(self.checkpoint(saved) == saved, 'history_changed')
        command = self._native_command(saved)
        if persist is not None:
            if self.terminal_status().get('barrier') == wake_receipt.BARRIER:
                relay = None
                if recovery_goal.withheld_here():
                    _require(not self.wake_barrier or not recovery_goal.pending(self), 'recovery_grant_pending')
                elif self.wake_barrier and (grant := recovery_goal.claim(self, saved, relay=self.relay_identity)):
                    relay = [grant['relay_pid'], grant['relay_ticks']]
                    command = recovery_goal.disable_goals(command, self.launch['codex_native_invocation'],
                                                          saved['session_id'])
                self._gated_wake(command, persist, relay=relay)
                return
            # A relay without the barrier keeps the legacy wake, which records
            # no ownership; an interruption of it is never recovered automatically.
            persist(None)
        self.prepare_respawn()
        _require(self.terminal_call('wake', command=command)['phase'] == 'waking', 'wake_failed')

    def relay_identity(self):
        """``[pid, start_ticks]`` of the authenticated relay peer behind the terminal socket."""
        with self._terminal_connection() as conn:
            return wake_receipt.relay_identity(transport.peer(conn))

    def _gated_wake(self, command, persist, *, relay=None):
        """Wake through ``prepare_wake`` and ``commit_wake`` on one authenticated connection.

        Invariant: ``persist`` is the daemon's durable callback. The relay holds
        its child before the provider exec until the second callback, which
        records that child's identity, has returned. Any failure before the
        commit closes the connection and the relay aborts the child; nothing
        here falls back to an unrecorded wake. A wake that spent a recovery
        grant names the relay that grant pinned: the connection must reach it.
        """
        token = wake_receipt.new_token()
        with self._terminal_connection() as conn:
            peer = wake_receipt.relay_identity(transport.peer(conn))
            _require(relay is None or relay == peer, 'generation_changed')
            receipt = wake_receipt.intent(token, peer, wake_receipt.boot_id())
            persist(receipt)
            self.prepare_respawn()
            self._terminal_send(conn, wake_receipt.PREPARE, token=token, command=command)
            receipt = wake_receipt.prepared(receipt, self._terminal_receive(conn), relay_pid=receipt['relay'][0])
            persist(receipt)
            self._terminal_send(conn, wake_receipt.COMMIT, token=token)
            _require(self._terminal_receive(conn).get('committed') is True, 'wake_failed')

    def restart_command(self, saved):
        command = self._native_command(saved)
        return self._wrap_terminal(command, waking=True) if self.uses_pane_terminal else command

    def frame_command(self, path):
        if not self.uses_pane_terminal:
            return super().frame_command(path)
        return self._wrap_terminal('', parked=True)

    def _wrap_terminal(self, command, **mode):
        from ccbd.interactive_hibernation import record_path

        return terminal_command(
            command, editor=self.editor, lease=self.layout.ccbd_lease_path,
            record=record_path(self.layout, self.runtime.agent_name), actor=self.runtime.agent_name,
            project=self.runtime.project_id, launch=self.launch['ccb_session_id'],
            omp_collab=self.runtime.provider == 'omp',
            frontend=getattr(self, 'frontend', None), **mode,
        )

    def confirm_frame(self, path):
        if not self.uses_pane_terminal:
            return super().confirm_frame(path)
        pid, dead, _, _ = self.pane()
        _require(not dead and self.frame_pane(path), 'frame_pane_changed')
        terminal = self.terminal_status()
        _require(terminal['phase'] == 'parked' and terminal['frame_ready'], 'frame_pane_changed')
        return pid

    def wait_for_frame(self, path):
        if not self.uses_pane_terminal:
            return super().wait_for_frame(path)
        deadline = monotonic() + 2
        while monotonic() < deadline and not self.pane()[1]:
            try:
                status = self.terminal_status()
            except OSError:
                pass
            else:
                if status['phase'] == 'parked' and status['frame_ready']:
                    break
            sleep(.02)
        return self.confirm_frame(path)

    def bind_editor(self, key):
        self.editor = Path(self.launch[key])
        prefix = f'ccb-{self.runtime.provider}-{os.getuid()}-'
        _require(self.editor.is_absolute() and self.editor.name == 'residency.sock'
                 and self.editor.parent.name.startswith(prefix), 'session_conflict')

    def _request(self, operation, *, expected=None, commit=None, **fields):
        _private_directory(self.editor.parent)
        try:
            root, dead, _, attached = self.pane()
        except subprocess.SubprocessError as exc:
            raise NativeConflict('pane_unavailable') from exc
        _require(not dead and (operation != 'interactive_exit' or not attached), 'pane_conflict')
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(4)
            conn.connect(str(self.editor))
            pid = transport.peer(conn)
            ancestry = self._ancestry(pid, root)
            _require(expected is None or expected == ancestry, 'pane_process_unknown')
            if commit:
                commit()
            transport.send(conn, dict(operation=operation, actor=self.runtime.agent_name,
                                      launch=self.launch['ccb_session_id'], **fields))
            result = transport.receive(conn, limit=16384)
        _require(result.get('pid') == pid and isinstance(result.get('instance'), str), 'native_unknown')
        return result, ancestry

    @staticmethod
    def _ancestry(pid, root):
        source = LinuxSource()
        seen = []
        while len(seen) < 8:
            info = source.info(pid)
            _require(source.children(pid) == ([seen[-1][0]] if seen else []), 'background_work')
            seen.append([pid, info.start])
            if pid == root:
                return seen
            pid = info.ppid
        raise NativeConflict('pane_process_unknown')

    def prepare_respawn(self):
        self.editor.parent.mkdir(mode=0o700, exist_ok=True)
        _private_directory(self.editor.parent)
        try:
            info = self.editor.lstat()
        except FileNotFoundError:
            return
        _require(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid(), 'residency_socket_owner')
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(1)
            try:
                conn.connect(str(self.editor))
            except OSError as exc:
                if exc.errno != ECONNREFUSED:
                    raise
                self.editor.unlink()
            else:
                raise NativeConflict('residency_socket_in_use')
