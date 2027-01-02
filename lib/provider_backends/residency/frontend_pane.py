"""Ordinary panes with a native external editor and a separate activity source."""
from __future__ import annotations

from pathlib import Path
from provider_backends.residency import codex_modal
from provider_backends.residency.local_editor import LocalEditorPane
from provider_backends.residency.native_pane import NativeConflict, _require
from provider_execution.draft_observation import inspect_screen
from terminal_runtime.tmux_backend import TmuxBackend


class FrontendPane(LocalEditorPane):
    def __init__(self, runtime, launch, layout):
        super().__init__(runtime, launch, layout, session_directory=False)
        provider = self.frontend = runtime.provider
        _require(self.uses_pane_terminal and launch.get(f'{provider}_native_residency') is True
                 and not launch.get('ccb_worker_signature'), 'session_conflict')
        self.bind_editor(f'{provider}_residency_socket')
        self.runtime_dir = Path(launch['runtime_dir'])

    def native(self, operation):
        return self._probe(self.terminal_status())

    def handoff(self):
        """Identity of the editor a waking relay owns, read before anything on the screen is.

        Invariant: the child pid, generation, selected session, turn activity and input epoch come
        from the relay, the editor endpoint and the provider's own history. No menu, cursor,
        wording, width or highlight is consulted, so an unrecognized layout never keeps the human
        from the keyboard. Only the gated Codex route has a handoff: the daemon proves it against
        the wake receipt before asking the relay for admission, and the composer probe decides
        publication apart from it.
        """
        terminal = self.terminal_status()
        _require(self.wake_barrier, 'editor_unavailable')
        result, ancestry, active = self._observe(terminal)
        return {**result, 'active': active,
                'human_input_supported': terminal.get('human_input_supported') is True,
                'human_input_admitted': terminal.get('human_input_admitted') is True}, ancestry

    def _observe(self, terminal):
        """The editor's identity and turn activity, apart from whatever the screen shows."""
        child = terminal.get('child')
        _require(type(child) is int and child > 0 and isinstance(terminal['generation'], str), 'editor_unavailable')
        root = self.pane()[0]
        try:
            ancestry = self.frontend_ancestry(terminal, root)
            identity, active, epoch = self.observe_session(terminal)
        except NativeConflict as exc:
            if terminal['phase'] == 'waking' and exc.reason == 'background_work':
                # Startup helpers can briefly exist after the TUI process starts.
                raise NativeConflict('editor_unavailable') from exc
            raise
        result = dict(pid=ancestry[0][0], runtime_instance_id=terminal['generation'], **identity,
                      activity_epoch=epoch, **self._input_state(terminal))
        return result, ancestry, active

    def _probe(self, terminal):
        result, ancestry, active = self._observe(terminal)
        backend = TmuxBackend(socket_path=self.runtime.tmux_socket_path)
        screen = backend.capture_composer(self.runtime.pane_id)
        if screen['blocked']:
            raise NativeConflict('editor_unavailable')
        if self.wake_barrier and terminal['phase'] == 'waking' and codex_modal.awaiting_user(screen):
            # Diagnostic evidence of a native question only the human may answer. The keyboard
            # handoff serves it whatever the screen looks like; this authorizes nothing itself.
            _require(screen['binding'].endswith(f':{self.runtime.pane_id}:{ancestry[-1][0]}')
                     and screen == backend.capture_composer(self.runtime.pane_id), 'editor_unavailable')
            reason = 'native_busy' if active else 'awaiting_user'
        else:
            editor = inspect_screen(self.runtime.provider, screen, binding=screen['binding'])
            if active or editor.reason == 'provider_busy':
                reason = 'native_busy'
            elif editor.state == 'nonempty':
                reason = 'editor_draft'
            elif editor.state != 'empty':
                raise NativeConflict('editor_unavailable')
            else:
                reason = ''
        result.update(state='blocked' if reason else 'idle', reason=reason, ingress_ready=not reason)
        return result, ancestry

    def frontend_ancestry(self, terminal, root):
        return self._ancestry(terminal['child'], root)

    def exit(self, ancestry, *, commit, runtime_instance_id, terminal_input_epoch, **snapshot):
        terminal = self.terminal_status()

        def guarded_commit():
            probe, current = self._probe(terminal)
            _require(ancestry == current and probe['runtime_instance_id'] == runtime_instance_id
                     and probe['terminal_input_epoch'] == terminal_input_epoch
                     and probe['state'] == 'idle'
                     and all(probe[key] == value for key, value in snapshot.items()), 'snapshot_conflict')
            commit()

        return self._exit_editor(ancestry, commit=guarded_commit, terminal_input_epoch=terminal_input_epoch,
                                 native={'instance': runtime_instance_id})

    @staticmethod
    def _editor_identity(probe):
        return {'instance': probe['runtime_instance_id']}
