"""Native sleep and exact resume for an ordinary, CCB-owned OMP pane."""
from __future__ import annotations

import os
import socket
import stat
import subprocess
from pathlib import Path

from provider_backends.omp.checkpoint import checkpoint
from provider_backends.omp.session import render_restart_command
from provider_backends.omp.worker import peer, process, receive, send
from resource_usage.linux import LinuxSource


class NativeConflict(RuntimeError):
    pass


def _require(condition, reason):
    if not condition:
        raise NativeConflict(reason)


class InteractiveOmp:
    def __init__(self, runtime, launch, layout):
        self.runtime = runtime
        self.launch = launch
        self.cwd = Path(launch['work_dir']).resolve(strict=True)
        self.sessions = layout.agent_provider_state_dir(runtime.agent_name, 'omp') / 'sessions'
        runtime_dir = layout.agent_provider_runtime_dir(runtime.agent_name, 'omp')
        _require(launch.get('active') is not False and launch.get('omp_restore_enabled') is True
                 and not launch.get('omp_explicit_session_control')
                 and not launch.get('omp_worker_mode') and not launch.get('omp_worker_signature')
                 and launch.get('ccb_project_id') == runtime.project_id and launch.get('ccb_session_id')
                 and launch.get('agent_name') == runtime.agent_name and launch.get('provider') == 'omp'
                 and launch.get('pane_id') == runtime.pane_id
                 and launch.get('tmux_socket_path') == runtime.tmux_socket_path
                 and launch.get('workspace_path') == runtime.workspace_path
                 and launch.get('omp_session_dir') == str(self.sessions)
                 and launch.get('runtime_dir') == str(runtime_dir), 'session_conflict')
        self.editor = launch['omp_draft_guard_socket']

    def _tmux(self, *args):
        return subprocess.check_output(
            ['tmux', '-S', self.runtime.tmux_socket_path, *args], text=True, timeout=2,
            stderr=subprocess.DEVNULL,
        ).strip()

    def pane(self):
        rt = self.runtime
        fields = ('pane_id', 'pane_pid', 'pane_dead', 'pane_dead_status', 'pane_in_mode', 'session_attached',
                  '@ccb_project_id', '@ccb_agent', '@ccb_managed_by', '@ccb_session_id')
        values = self._tmux('display-message', '-p', '-t', rt.pane_id,
                            '|'.join('#{' + field + '}' for field in fields)).split('|')
        _require(len(values) == len(fields) and values[0] == rt.pane_id and values[2] in {'0', '1'}
                 and values[6:] == [rt.project_id, rt.agent_name, 'ccbd', self.launch['ccb_session_id']],
                 'pane_conflict')
        return int(values[1]), values[2] == '1', values[3], values[4] != '0' or values[5] != '0'

    def native(self, operation, **fields):
        rt = self.runtime
        root, dead, _, _ = self.pane()
        _require(not dead, 'pane_conflict')
        source = LinuxSource()
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(4)
            conn.connect(self.editor)
            pid = peer(conn)
            ancestry = self._ancestry(source, pid, root)
            send(conn, dict(operation=operation, actor=rt.agent_name,
                            launch_session_id=self.launch['ccb_session_id'], **fields))
            result = receive(conn)
        _require(result.get('pid') == pid and result.get('residency_version') == 1, 'native_unknown')
        return result, ancestry

    def exit(self, ancestry, *, commit, **snapshot):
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
        return checkpoint(probe, work_dir=self.cwd, session_dir=self.sessions)

    def restart_command(self, saved):
        command = render_restart_command(self.launch.get('omp_restart_start_cmd_template') or '',
                                         saved['session_path'])
        _require(command, 'exact_resume_unavailable')
        return command

    def respawn(self, saved):
        _require(self.pane()[1] and self.checkpoint(saved) == saved, 'history_changed')
        # A normal Collab exit removes the private socket directory. Its
        # binding file and launch identity are still those of this pane.
        endpoint = Path(self.launch['omp_collab_socket'])
        _require(endpoint.is_absolute() and endpoint.name == 'bridge.sock'
                 and endpoint.parent.name.startswith(f'ccb-omp-{os.getuid()}-'), 'collab_binding_unknown')
        endpoint.parent.mkdir(mode=0o700, exist_ok=True)
        info = endpoint.parent.lstat()
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
                 'collab_binding_unknown')
        # No -k: tmux itself refuses to replace a live process, including one started concurrently.
        self._tmux('respawn-pane', '-t', self.runtime.pane_id, '-c', str(self.cwd), self.restart_command(saved))


def exited(ancestry):
    for pid, start in ancestry:
        try:
            if process(pid)[1] == start:
                return False
        except (FileNotFoundError, ProcessLookupError):
            continue
    return True


def _idle_daemon(source, parent, child):
    # This service has its own session and process group. The Collab
    # launcher's teardown therefore cannot signal it along with the TUI.
    return (source.info(child).name == 'omp daemon' and os.getsid(child) == os.getpgid(child) == child
            and Path(f'/proc/{child}/exe').samefile(f'/proc/{parent}/exe') and not source.children(child))
