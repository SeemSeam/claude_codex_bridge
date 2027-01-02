"""Native sleep and exact resume for an ordinary, CCB-owned OMP pane."""
from __future__ import annotations

import os
import socket
import stat
from pathlib import Path

from provider_backends.omp.checkpoint import checkpoint
from provider_backends.omp.session import render_restart_command
from provider_backends.omp.worker import peer, process, receive, send
from resource_usage.linux import LinuxSource
from provider_backends.residency.local_editor import LocalEditorPane
from provider_backends.residency.native_pane import NativeConflict, _require, exited


class InteractiveOmp(LocalEditorPane):
    def __init__(self, runtime, launch, layout):
        super().__init__(runtime, launch, layout)
        _require(runtime.provider == 'omp' and launch.get('omp_restore_enabled') is True
                 and not launch.get('omp_explicit_session_control')
                 and not launch.get('omp_worker_mode') and not launch.get('omp_worker_signature'), 'session_conflict')
        self.editor = Path(launch['omp_collab_socket'])
        self.composer = launch['omp_draft_guard_socket']

    def native(self, operation, **fields):
        terminal = self.terminal_status() if self.uses_pane_terminal else None
        rt = self.runtime
        root, dead, _, _ = self.pane()
        _require(not dead, 'pane_conflict')
        source = LinuxSource()
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(4)
            conn.connect(self.composer)
            pid = peer(conn)
            ancestry = self._ancestry(source, pid, root)
            send(conn, dict(operation=operation, actor=rt.agent_name,
                            launch_session_id=self.launch['ccb_session_id'], **fields))
            result = receive(conn)
        _require(result.get('pid') == pid and result.get('residency_version') == 1, 'native_unknown')
        return {**result, **self._input_state(terminal)}, ancestry

    @staticmethod
    def _editor_identity(probe):
        return dict(instance=probe['runtime_instance_id'], session_id=probe['session_id'], leaf_id=probe['leaf_id'])

    def exit(self, ancestry, *, commit, session_path=None, terminal_input_epoch=None, **snapshot):
        if self.uses_pane_terminal:
            native = dict(instance=snapshot.pop('runtime_instance_id'), **snapshot)
            return self._exit_editor(ancestry, commit=commit, terminal_input_epoch=terminal_input_epoch, native=native)
        rt = self.runtime
        root, dead, _, attached = self.pane()
        _require(not dead and not attached, 'pane_conflict')
        # Exit passes through Collab's admission lock. A Mobile input admitted
        # after the native probe must block sleep just like a new queued ask.
        source = LinuxSource()
        _require(self._ancestry(source, ancestry[0][0], root) == ancestry, 'pane_conflict')
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(4)
            conn.connect(self.launch['omp_collab_socket'])
            wrapper = peer(conn)
            _require(any(pid == wrapper and process(pid)[1] == born for pid, born in ancestry[1:]),
                     'pane_process_unknown')
            commit()
            send(conn, dict(operation='interactive_exit', actor=rt.agent_name,
                            launch_session_id=self.launch['ccb_session_id'], **snapshot))
            reply = receive(conn)
        result = reply.get('result')
        _require(reply.get('actor') == rt.agent_name
                 and reply.get('launch_session_id') == self.launch['ccb_session_id']
                 and isinstance(result, dict), 'sleep_not_confirmed')
        return result

    @staticmethod
    def _ancestry(source, pid, root):
        """Prove the launcher chain. OMP's idle, detached service outlives the TUI."""
        seen = []
        while len(seen) < 8:
            info = source.info(pid)
            children = source.children(pid)
            if not seen:
                _require(all(_idle_daemon(source, pid, child) for child in children), 'background_work')
            else:
                _require(children == [seen[-1][0]], 'background_work')
            seen.append([pid, info.start])
            if pid == root:
                return seen
            pid = info.ppid
        raise NativeConflict('pane_process_unknown')

    def checkpoint(self, probe):
        try:
            return checkpoint(probe, work_dir=self.cwd, session_dir=self.sessions)
        except ValueError as exc:
            raise NativeConflict(str(exc)) from exc

    def _native_command(self, saved):
        command = render_restart_command(self.launch.get('omp_restart_start_cmd_template') or '',
                                         saved['session_path'])
        _require(command, 'exact_resume_unavailable')
        return command

    def prepare_respawn(self):
        # A normal Collab exit removes the private socket directory. Its
        # binding file and launch identity are still those of this pane.
        endpoint = Path(self.launch['omp_collab_socket'])
        _require(endpoint.is_absolute() and endpoint.name == 'bridge.sock'
                 and endpoint.parent.name.startswith(f'ccb-omp-{os.getuid()}-'), 'collab_binding_unknown')
        endpoint.parent.mkdir(mode=0o700, exist_ok=True)
        info = endpoint.parent.lstat()
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
                 'collab_binding_unknown')


def _idle_daemon(source, parent, child):
    # This service has its own session and process group. The Collab
    # launcher's teardown therefore cannot signal it along with the TUI.
    return (source.info(child).name == 'omp daemon' and os.getsid(child) == os.getpgid(child) == child
            and Path(f'/proc/{child}/exe').samefile(f'/proc/{parent}/exe') and not source.children(child))
