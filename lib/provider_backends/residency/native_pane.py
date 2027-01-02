"""Tmux identity and retained screen for native-pane residency."""
from __future__ import annotations

from pathlib import Path
import shlex
import subprocess
import sys
from time import monotonic, sleep

from provider_backends.residency.transport import process
from terminal_runtime import retained_frame

PROVIDERS = frozenset({'omp', 'pi', 'opencode', 'claude', 'codex'})
WORKER_HANDOFF_PROVIDERS = PROVIDERS


def binding_for(runtime, launch, layout):
    if runtime.provider == 'omp':
        from provider_backends.omp.interactive_residency import InteractiveOmp
        return InteractiveOmp(runtime, launch, layout)
    if runtime.provider == 'pi':
        from provider_backends.pi.interactive_residency import InteractivePi
        return InteractivePi(runtime, launch, layout)
    if runtime.provider == 'opencode':
        from provider_backends.opencode.interactive_residency import InteractiveOpenCode
        return InteractiveOpenCode(runtime, launch, layout)
    if runtime.provider == 'claude':
        from provider_backends.claude.interactive_residency import InteractiveClaude
        return InteractiveClaude(runtime, launch, layout)
    if runtime.provider == 'codex':
        from provider_backends.codex.interactive_residency import InteractiveCodex
        return InteractiveCodex(runtime, launch, layout)
    raise NativeConflict('provider_unverified')


class NativeConflict(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _require(condition, reason):
    if not condition:
        raise NativeConflict(reason)


class NativePane:
    uses_pane_terminal = False

    def __init__(self, runtime, launch, layout, *, session_directory=True):
        self.runtime = runtime
        self.launch = launch
        self.cwd = Path(launch['work_dir']).resolve(strict=True)
        provider = runtime.provider
        self.sessions = layout.agent_provider_state_dir(runtime.agent_name, provider) / 'sessions'
        runtime_dir = layout.agent_provider_runtime_dir(runtime.agent_name, provider)
        _require(launch.get('active') is not False and launch.get('ccb_project_id') == runtime.project_id
                 and launch.get('ccb_session_id') and launch.get('agent_name') == runtime.agent_name
                 and launch.get('provider') == provider and launch.get('pane_id') == runtime.pane_id
                 and launch.get('tmux_socket_path') == runtime.tmux_socket_path
                 and launch.get('workspace_path') == runtime.workspace_path
                 and (not session_directory or launch.get(f'{provider}_session_dir') == str(self.sessions))
                 and launch.get('runtime_dir') == str(runtime_dir), 'session_conflict')

    def _tmux(self, *args, strip=True):
        output = subprocess.check_output(
            ['tmux', '-S', self.runtime.tmux_socket_path, *args], timeout=2,
            stderr=subprocess.DEVNULL,
        ).decode('utf-8')
        return output.strip() if strip else output

    def pane(self):
        pid, dead, status, in_mode, attached = self.pane_state()
        return pid, dead, status, in_mode or attached

    def pane_state(self):
        rt = self.runtime
        fields = ('pane_id', 'pane_pid', 'pane_dead', 'pane_dead_status', 'pane_in_mode', 'session_attached',
                  '@ccb_project_id', '@ccb_agent', '@ccb_managed_by', '@ccb_session_id')
        values = self._tmux('display-message', '-p', '-t', rt.pane_id,
                            '|'.join('#{' + field + '}' for field in fields)).split('|')
        _require(len(values) == len(fields) and values[0] == rt.pane_id and values[2] in {'0', '1'}
                 and values[6:] == [rt.project_id, rt.agent_name, 'ccbd', self.launch['ccb_session_id']],
                 'pane_conflict')
        return int(values[1]), values[2] == '1', values[3], values[4] != '0', values[5] != '0'

    def capture_frame(self):
        self.pane()  # Check ownership before reading a window.
        try:
            return retained_frame.capture(self._tmux, self.runtime.pane_id)
        except ValueError as exc:
            reason = 'pane_resized' if str(exc) == 'pane_resized' else 'frame_unavailable'
            raise NativeConflict(reason) from exc

    def paint_frame(self, path):
        _require(self.pane()[1], 'pane_conflict')
        pane = self.runtime.pane_id
        self._tmux('set-option', '-p', '-t', pane, 'remain-on-exit-format', '')
        self._tmux('respawn-pane', '-t', pane, self.frame_command(path))

    def replace_placeholder(self, path):
        # The caller has just authenticated the start flow's own placeholder.
        rt = self.runtime
        pane = rt.pane_id
        self._tmux('set-option', '-p', '-t', pane, 'remain-on-exit', 'on',
                   ';', 'set-option', '-p', '-t', pane, 'remain-on-exit-format', '',
                   ';', 'respawn-pane', '-k', '-t', pane, '-c', str(self.cwd), self.frame_command(path),
                   ';', 'set-option', '-p', '-t', pane, '@ccb_session_id', self.launch['ccb_session_id'])

    def confirm_frame(self, path):
        pid, dead, status, _ = self.pane()
        _require(dead and status == '0' and self.frame_pane(path), 'frame_pane_changed')
        return pid

    def wait_for_frame(self, path):
        deadline = monotonic() + 2
        while not self.pane()[1] and monotonic() < deadline:
            sleep(0.02)
        return self.confirm_frame(path)

    @staticmethod
    def frame_command(path):
        return 'exec ' + shlex.join([sys.executable, '-I', retained_frame.__file__, str(path)])

    def frame_pane(self, path):
        return self.started_with(self.frame_command(path))

    def started_with(self, expected):
        # tmux quotes pane_start_command as a single argument. Compare the command
        # text it stored rather than inferring ownership from a different PID.
        command = self._tmux('display-message', '-p', '-t', self.runtime.pane_id, '#{pane_start_command}')
        return shlex.split(command) == [expected]

    def restore_exit_format(self, frame):
        args = ['set-option', '-p', '-t', self.runtime.pane_id]
        if frame['exit_format'] is None:
            self._tmux(*args, '-u', 'remain-on-exit-format')
        else:
            self._tmux(*args, 'remain-on-exit-format', frame['exit_format'])

    def matches_wake_checkpoint(self, before, probe):
        after = self.checkpoint(probe)
        return {**after, 'leaf_id': before['leaf_id']} == before

    def respawn(self, saved):
        _require(self.pane()[1] and self.checkpoint(saved) == saved, 'history_changed')
        self.prepare_respawn()
        # tmux refuses to replace a live process when called without -k.
        self._tmux('respawn-pane', '-t', self.runtime.pane_id, '-c', str(self.cwd), self.restart_command(saved))


def exited(ancestry):
    for pid, start in ancestry:
        try:
            if process(pid)[1] == start:
                return False
        except (FileNotFoundError, ProcessLookupError):
            continue
    return True
