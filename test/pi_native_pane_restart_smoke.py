"""Real ordinary Pi history, exact native hibernation, and project and tmux restart."""
from __future__ import annotations

import os
from pathlib import Path
import signal
from threading import Event
from unittest.mock import patch
import uuid

from omp_legacy_restart_smoke import LegacyRestart
from omp_worker_fixture import WORKER, digest, isolated_run


class PiNativeRestart(LegacyRestart):
    provider = 'pi'

    def settings(self, name):
        env, args = super().settings(name)
        return env, args[:-1]  # OMP's --no-title is not a Pi option.

    def write_config(self, **kwargs):
        super().write_config(**kwargs)
        config = self.root / '.ccb/ccb.config'
        config.write_text(config.read_text().replace(':omp', ':pi'))
        extension = self.root / 'local.ts'
        extension.write_text('import { Type } from "@sinclair/typebox";\n' + extension.read_text()
                             .replace('pi.zod.object', 'Type.Object').replace('pi.zod.string', 'Type.String'))

    def seed_provider_source(self):
        agent = self.root / '.pi/agent'
        agent.mkdir(parents=True)
        settings = agent / 'settings.json'
        settings.write_text('{"quietStartup":true,"hideThinkingBlock":true}\n')
        return {settings: self.file_fingerprint(settings)}

    def restore_binding(self):
        from provider_backends.pi.session import resume_binding_for_launch

        return resume_binding_for_launch(
            self.launch_record_path(), agent_name=WORKER, project_id=self.app.project_id,
            work_dir=Path(self.launch_record()['work_dir']),
            session_dir=self.app.paths.agent_provider_state_dir(WORKER, 'pi') / 'sessions',
        )

    def rebuild_running_namespace(self, session_id):
        super().rebuild_running_namespace(session_id)
        n = WORKER
        draft = 'unsent Pi draft'
        self.type(n, draft)
        self.wait('Pi draft is visible to the native editor', lambda: self.native(n).get('draft_sha256') == digest(draft))
        refused = self.manual('sleep', n)
        assert refused['last_result'] == 'blocked' and refused['reason'] == 'draft_pending', refused
        tokens = ['pi-draft-queue-' + uuid.uuid4().hex for _ in range(2)]
        turns = [self.loop.expect(n, token) for token in tokens]
        for token in tokens:
            self.ask(token)
        self.wait('first Pi ask reached the protected dispatch route', lambda: any(
            job.request.body == tokens[0] and job.status.value == 'running'
            for job in self.app.dispatcher._job_store.list_agent(n)
        ))
        assert self.native(n)['draft_sha256'] == digest(draft)
        assert all(not turn.requests for turn in turns)
        self.press(n, 'C-u')
        for turn in turns:
            self.wait('Pi accepted the next queued ask after the editor cleared', lambda: turn.state == 'open')
            refused = self.manual('sleep', n)
            assert refused['last_result'] == 'blocked', refused
            turn.release.set()
        self.wait('both Pi requests completed', lambda: len({
            job.request.body for job in self.app.dispatcher._job_store.list_agent(n)
            if job.request.body in tokens and job.status.value == 'completed'
        }) == 2)
        assert [turn.turn.marker for turn in self.loop.history(n, 'task')][-2:] == tokens
        assert all(draft not in turn.primary.shape.raw for turn in turns)
        assert self.native(n)['session_id'] == session_id
        self.stage('Pi draft stayed unsent and queued asks were delivered once in FIFO order')
        self.assert_single_wake()
        self.assert_keyboard_wake()
        self.assert_narrow_frame(session_id)
        self.assert_automatic_sleep(session_id)

    def assert_single_wake(self):
        from ccbd.services.dispatcher_runtime.residency_runtime.workers import NativeBusy
        from provider_backends.residency.native_pane import exited

        n = WORKER
        with self.attached_terminal() as keyboard:
            self.wait('ordinary Pi editor ready for attached sleep', self.ready_to_sleep)
            pane = self.panes[n]
            pane_pid = self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}')
            self.set_idle(n, 1)
            try:
                self.wait('Auto slept Pi while its tmux terminal stayed attached', lambda: self.state(n) == 'hibernated')
            finally:
                self.set_idle(n, self.idle)
            saved = self.checkpoint(n)
            assert self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}') == pane_pid
            assert exited(saved['ancestry'])
            self.assert_frame(saved['frame']['screen'])

            slot = self.workers[n]
            from provider_backends.pi.interactive_residency import InteractivePi

            # The forced startup failure is armed before the first keystroke: the
            # typed draft itself must start the wake whose editor then fails.
            with patch.object(InteractivePi, '_native_command', return_value='exit 7'):
                os.write(keyboard, b'Pi draft typed ')
                failed = self.wait('typed Pi input alone woke into the failing Pi editor',
                                   lambda: self.blocked_keyboard_wake(n))
            assert failed['reason'] == 'wake_failed', failed
            assert slot._binding().terminal_status()['pending_input']
            stop = self.client.request('shutdown')
            assert stop['state'] == 'worker_not_settled', stop
            assert stop['unsettled_workers'] == [{'agent_name': n, 'reason': 'draft_pending'}], stop
            assert self.checkpoint(n)['checkpoint'] == saved['checkpoint']
            self.assert_frame(saved['frame']['screen'])

            offset = self.events[n].stat().st_size
            tokens = ['pi-concurrent-wake-' + uuid.uuid4().hex for _ in range(2)]
            turns = [self.loop.expect(n, token) for token in tokens]
            confirm = slot._confirm_wake
            allow_confirmation = Event()
            draft = 'Pi draft typed while the native wake is being verified'

            def defer_confirmation(binding, saved):
                if not allow_confirmation.is_set():
                    raise NativeBusy('wake_in_progress')
                return confirm(binding, saved)

            with patch.object(slot, '_confirm_wake', defer_confirmation):
                self.ask(tokens[0])
                wake = self.client.request('project_residency', {'action': 'wake', 'agent': n})
                assert wake['status'] == 'accepted', wake
                self.wait('new Pi editor started before wake commits', lambda: self.probe(n).get('ingress_ready'))
                assert self.checkpoint(n)['phase'] == 'waking'
                epoch = slot._binding().terminal_status()['input_epoch']
                os.write(keyboard, draft.removeprefix('Pi draft typed ').encode() + b'\r')
                self.wait('terminal buffered Pi input until the new editor is confirmed',
                          lambda: slot._binding().terminal_status()['input_epoch'] > epoch)
                assert self.native(n)['draft_sha256'] == digest('')
                assert all(not turn.requests for turn in turns)
                self.ask(tokens[1])
                allow_confirmation.set()

                def panel_result():
                    rows = self.client.request('project_residency', {'action': 'status'})['agents']
                    row = next(item for item in rows if item['name'] == n)
                    return row if row.get('last_action') == 'wake' and not row.get('pending') else None

                ended = self.wait('panel wake completed with the exact Pi editor and its draft', panel_result)
                assert ended['last_result'] == 'ok', ended
                self.wait('Pi received the original buffered draft',
                          lambda: self.native(n).get('draft_sha256') == digest(draft))
                assert self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}') == pane_pid
                assert all(not turn.requests for turn in turns)
            self.press(n, 'C-u')
            for turn in turns:
                self.wait('queued Pi turn reached the original native session', lambda: turn.state == 'open')
                turn.release.set()
            self.wait('both Pi requests finished after their shared wake', lambda: len({
                job.request.body for job in self.app.dispatcher._job_store.list_agent(n)
                if job.request.body in tokens and job.status.value == 'completed'
            }) == 2)
            woke_instances = {row['runtime_instance_id'] for row in self.events_since(n, offset)
                              if row['type'] == 'extension_ready'}
            assert len(woke_instances) == 1
            assert [turn.turn.marker for turn in self.loop.history(n, 'task')][-2:] == tokens
            assert all(draft not in turn.primary.shape.raw for turn in turns)
        self.stage('Pi kept the same attached pane and dispatched once in FIFO after its buffered draft cleared')

    def assert_keyboard_wake(self):
        from provider_backends.residency.native_pane import exited

        n = WORKER
        with self.attached_terminal() as keyboard:
            self.wait('ordinary Pi editor settled for the keyboard wake', self.ready_to_sleep)
            pane = self.panes[n]
            pane_pid = self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}')
            self.set_idle(n, 1)
            try:
                self.wait('Auto slept Pi for its keyboard wake cycle', lambda: self.state(n) == 'hibernated')
            finally:
                self.set_idle(n, self.idle)
            saved = self.checkpoint(n)
            assert exited(saved['ancestry'])
            offset = self.events[n].stat().st_size
            draft = 'Pi typed wake draft'
            os.write(keyboard, draft.encode())
            self.wait('the keyboard wake published the held Pi draft',
                      lambda: self.native(n).get('draft_sha256') == digest(draft))
            assert self.state(n) == 'resident'
            assert self.checkpoint(n) is None
            probe = self.probe(n)
            assert probe['session_id'] == saved['checkpoint']['session_id']
            assert probe['runtime_instance_id'] != saved['runtime_instance_id']
            assert self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}') == pane_pid
            woke_instances = {row['runtime_instance_id'] for row in self.events_since(n, offset)
                              if row['type'] == 'extension_ready'}
            assert len(woke_instances) == 1
            self.press(n, 'C-u')
            self.wait('Pi editor released the typed draft', self.ready_to_sleep)
            self.stage('Pi first typing alone reopened the same native session and kept the text unsent')

    def assert_narrow_frame(self, session_id):
        from omp_interactive_residency_smoke import visible_cells
        from provider_backends.residency.native_pane import NativePane

        self.wait('Pi editor idle before narrow-pane recovery', self.ready_to_sleep)
        slept = self.manual('sleep', WORKER)
        assert slept['last_result'] == 'ok', slept
        previous = self.checkpoint(WORKER)
        self.tmux('kill-server')
        replace_placeholder = NativePane.replace_placeholder

        def narrow_before_paint(binding, path):
            binding._tmux('resize-window', '-t', binding.runtime.pane_id, '-x', '60')
            replace_placeholder(binding, path)

        with patch.object(NativePane, 'replace_placeholder', narrow_before_paint):
            self.start_project()
        pane = self.panes[WORKER]
        width = int(self.tmux('display-message', '-p', '-t', pane, '#{pane_width}'))
        assert width < previous['frame']['cols']
        self.assert_sleeping_pane()
        expected = visible_cells(previous['frame']['screen'])
        actual = visible_cells(self.screen())
        # The fixture's prompt and answer are ASCII. Their text and styles must
        # still occupy the same cells and rows after painting into fewer columns.
        checked = 0
        for old_row, new_row in zip(expected, actual):
            text = ''.join(cell[0] for cell in old_row)
            if 'pi-concurrent-wake-' in text or 'local confirmation' in text:
                text_end = min(len(text.rstrip()), width)
                assert new_row[:text_end] == old_row[:text_end], (text, width)
                assert all(cell[0] == ' ' for cell in new_row[text_end:]), (text, width)
                checked += 1
        assert checked > 0
        assert self.checkpoint(WORKER)['checkpoint'] == previous['checkpoint']
        woke = self.manual('wake', WORKER)
        assert woke['last_result'] == 'ok' and self.probe(WORKER)['session_id'] == session_id, woke
        self.stage('Pi restored the same session after repainting into a narrower pane')


    def assert_automatic_sleep(self, session_id):
        from provider_backends.residency.native_pane import exited

        self.wait('narrow Pi editor settled before its idle timer', self.ready_to_sleep)
        self.set_idle(WORKER, 1)
        try:
            self.wait('project Auto put the idle Pi editor to sleep', lambda: self.state(WORKER) == 'hibernated')
        finally:
            self.set_idle(WORKER, self.idle)
        saved = self.checkpoint(WORKER)
        assert saved['checkpoint']['session_id'] == session_id and exited(saved['ancestry'])
        target = self.panes[WORKER]
        pid = int(self.tmux('display-message', '-p', '-t', target, '#{pane_pid}'))
        assert pid == saved['terminal_pid']
        os.kill(pid, signal.SIGTERM)
        restored = self.wait('Pi repainted after the parked relay exited', lambda: (
            self.checkpoint(WORKER) if self.checkpoint(WORKER).get('terminal_pid') != pid else None))
        assert restored['checkpoint'] == saved['checkpoint']
        self.assert_frame(saved['frame']['screen'])
        woke = self.manual('wake', WORKER)
        assert woke['last_result'] == 'ok' and self.probe(WORKER)['session_id'] == session_id, woke


if __name__ == '__main__':
    isolated_run(PiNativeRestart)
