"""Create real ordinary OMP history, stop the project, then reopen it under Auto."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import pty
import select
import sqlite3
import subprocess
import termios
from unittest.mock import patch
import uuid

from omp_interactive_residency_smoke import OMP_CONFIG, Interactive, visible_cells
from omp_worker_fixture import CALLER, WORKER, digest, isolated_run


class LegacyRestart(Interactive):
    """A project stop destroys the old runtime while its native conversation remains."""

    def __init__(self, root, loop):
        super().__init__(root, loop)
        self.modes[CALLER] = 'ondemand'

    def settings(self, name):
        env, args = super().settings(name)
        if name == CALLER:
            env.pop('CCB_RESIDENCY', None)
        return env, args

    def write_legacy_config(self):
        self.write_config(seed_ordinary_record=False)
        config = self.root / '.ccb/ccb.config'
        original = config.read_text()
        self.auto_config = original + '\n[residency]\ndefault_mode = "auto"\n'
        config.write_text(original + '\n[residency]\ndefault_mode = "always"\n')

    def run(self):
        self.write_legacy_config()
        provider_source = self.seed_provider_source()
        try:
            self.mount()
            previous_project = self.app.project_id
            previous_launch = self.launches[WORKER]
            previous, marker = self.seed_conversation()
            self.stop_project(previous['pid'])
            after_stop = self.restore_binding()

            config = self.root / '.ccb/ccb.config'
            config.write_text(self.auto_config)
            self.mount()
            assert self.app.project_id == previous_project
            assert self.launches[WORKER] != previous_launch

            after = self.wait('reopened native editor', lambda: self.ready_session(previous_pid=previous['pid']))
            assert after['session_id'] == previous['session_id'], {
                'after_stop': after_stop[f'{self.provider}_resume_status'],
                'launch_resume': self.launch_record()[f'{self.provider}_resume_status'],
            }
            assert self.workers[WORKER].panel_mode == 'auto'
            self.assert_wake(previous['session_id'], marker)
            self.rebuild_running_namespace(previous['session_id'])
            if self.launch_record().get('omp_pane_terminal'):
                self.assert_attached_sleep(previous['session_id'], marker)
            for path, fingerprint in provider_source.items():
                assert self.file_fingerprint(path) == fingerprint, path.name
            self.stage(f'external {self.provider} source files unchanged')
        finally:
            self.unmount()
            self.cleanup()

    def seed_provider_source(self):
        source = self.root / '.omp/agent'
        source.mkdir(parents=True, exist_ok=True)
        config, credentials = source / 'config.yml', source / 'agent.db'
        config.write_text(OMP_CONFIG)
        with sqlite3.connect(credentials) as connection:
            connection.executescript("""
                CREATE TABLE auth_schema_version (id INTEGER PRIMARY KEY, version INTEGER NOT NULL);
                CREATE TABLE auth_credentials (
                    id INTEGER PRIMARY KEY, provider TEXT NOT NULL, credential_type TEXT NOT NULL,
                    data TEXT NOT NULL, disabled_cause TEXT, identity_key TEXT,
                    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
                );
                INSERT INTO auth_schema_version VALUES (1, 4);
                INSERT INTO auth_credentials VALUES
                    (1, 'fixture', 'api_key', '{"key":"only-in-isolated-fixture"}', NULL, NULL, 1, 1);
            """)
        credentials.chmod(0o600)
        return {path: self.file_fingerprint(path) for path in (config, credentials)}

    @staticmethod
    def file_fingerprint(path):
        info = path.stat()
        return path.read_bytes(), info.st_mode, info.st_mtime_ns

    def seed_conversation(self):
        assert WORKER not in self.workers
        self.wait('old ordinary editor', self.ready_session)
        marker = 'legacy-context-' + uuid.uuid4().hex[:8].translate(str.maketrans('0123456789', 'ghijklmnop'))
        initial = self.loop.expect(WORKER, marker, kind='direct', hold=0)
        self.type(WORKER, marker)
        self.press(WORKER, 'Enter')
        self.wait('old conversation completed', lambda: initial.state == 'done')

        def history_settled():
            session = self.ready_session()
            if session and session.get('session_file'):
                path = Path(session['session_file']).resolve()
                assert path.is_relative_to(self.root)
                if (path.is_file() and marker in path.read_text()
                        and self.restore_binding().get(f'{self.provider}_resume_session_id') == session['session_id']):
                    return session
            return None

        return self.wait('old native history settled', history_settled), marker

    def launch_record_path(self):
        from provider_core.pathing import session_filename_for_agent

        return self.app.paths.ccb_dir / session_filename_for_agent(self.provider, WORKER)

    def launch_record(self):
        return json.loads(self.launch_record_path().read_bytes())

    def restore_binding(self):
        from provider_backends.omp.session import resume_binding_for_launch

        return resume_binding_for_launch(
            self.launch_record_path(), agent_name=WORKER, project_id=self.app.project_id,
            work_dir=Path(self.launch_record()['work_dir']),
            session_dir=self.app.paths.agent_provider_state_dir(WORKER, 'omp') / 'sessions',
        )

    def ready_session(self, *, previous_pid=None):
        current = self.native(WORKER)
        if (current.get('pid') and current['pid'] != previous_pid and current.get('session_id')
                and current.get('idle') and not current.get('pending')):
            return current
        return None

    def stop_project(self, native_pid=None):
        from provider_backends.omp.interactive_residency import exited
        from provider_backends.residency.transport import process

        identities = [(pid, process(pid)[1]) for pid in {self.owners[WORKER], native_pid} if pid is not None
                      and Path(f'/proc/{pid}').exists()]
        stopped = self.client.request('shutdown')
        assert stopped['state'] == 'unmounted' and not stopped['unsettled_workers'], stopped
        self.thread.join(10)
        assert not self.thread.is_alive(), 'project daemon did not stop'
        self.thread = None
        self.wait('old pane and native processes exited', lambda: exited(identities))
        panes = subprocess.run(
            [*self.base, 'list-panes', '-a', '-F', '#{@ccb_project_id}'],
            check=False, capture_output=True, text=True, timeout=4,
        )
        assert self.app.project_id not in panes.stdout.splitlines(), 'old project pane survived the shutdown'

    def assert_wake(self, previous_session, marker):
        from ccbd.supervision.recovery_transitions import RECOVERY_STABILITY_WINDOW_S

        n = WORKER
        # Ordinary-pane supervision can require a full stability interval after a namespace rebuild.
        self.wait('native session available for auto residency', self.ready_to_sleep,
                  timeout=RECOVERY_STABILITY_WINDOW_S + 30)
        awake_frame = self.screen()
        assert marker in awake_frame, 'restored native frame does not show the prior prompt'
        slept = self.manual('sleep', n)
        assert slept['state'] == 'hibernated' and slept['last_result'] == 'ok', slept
        retained_frame = self.screen()
        assert visible_cells(retained_frame) == visible_cells(self.checkpoint(n)['frame']['screen'])
        assert marker in retained_frame
        self.assert_corrupt_stop_refused()
        self.restart_asleep(retained_frame, corrupt=True)
        self.wake_from_attached_terminal(previous_session)
        self.wait('native session idle again after the foreground wake', self.ready_to_sleep,
                  timeout=RECOVERY_STABILITY_WINDOW_S + 30)
        slept = self.manual('sleep', n)
        assert slept['state'] == 'hibernated' and slept['last_result'] == 'ok', slept
        self.restart_asleep(self.screen(), interrupt=True)

        token = 'restart-wake-' + uuid.uuid4().hex
        turn = self.loop.expect(n, token)
        self.ask(token)
        self.wait('queued request reached the reopened session', lambda: turn.state == 'open')
        assert marker in turn.primary.shape.raw
        turn.release.set()
        self.wait('queued request completed', lambda: any(
            job.request.body == token and job.status.value == 'completed'
            for job in self.app.dispatcher._job_store.list_agent(n)
        ))
        self.wait('same session ready after wake', lambda: self.probe(n).get('ingress_ready'))
        assert self.probe(n)['session_id'] == previous_session
        assert [record.turn.marker for record in self.loop.history(n, 'task')] == [token]
        print(json.dumps({
            'ordinary_project_restarted': True,
            'native_session_preserved': True,
            'previous_context_recovered': True,
            'ask_delivered_once': True,
            'captured_frame_retained': True,
            'prior_prompt_still_visible': marker in retained_frame,
            'foreground_key_woke': True,
            'sleeping_project_restarted_twice': True,
            'corrupt_checkpoint_stop_refused': True,
            'corrupt_checkpoint_start_retried': True,
            'interrupted_rebind_retried': True,
        }), flush=True)

    def assert_corrupt_stop_refused(self):
        from storage.atomic import atomic_write_json

        worker = self.workers[WORKER]
        saved = self.checkpoint(WORKER)
        invalid = {**saved['checkpoint'], 'session_id': uuid.uuid4().hex}
        atomic_write_json(worker.path, {**saved, 'checkpoint': invalid})
        try:
            refused = self.client.request('shutdown')
            assert refused['state'] == 'worker_not_settled' and refused['unsettled_workers'][0]['agent_name'] == WORKER, refused
            assert self.thread.is_alive()
        finally:
            atomic_write_json(worker.path, saved)

    def restart_asleep(self, retained_frame, *, corrupt=False, interrupt=False):
        from ccbd import interactive_hibernation_restart as restart
        from ccbd.socket_client import CcbdClientError
        from storage.atomic import atomic_write_json

        launch_id = self.launches[WORKER]
        saved = self.checkpoint(WORKER)
        history = saved['checkpoint']
        self.stop_project()
        assert self.checkpoint(WORKER)['checkpoint'] == history
        self.mount(start=False)
        path = self.workers[WORKER].path
        if corrupt:
            revision_key = 'revision' if 'revision' in history else 'fingerprint'
            bad = {**history, revision_key: '0' * 64}
            atomic_write_json(path, {**saved, 'checkpoint': bad})
            try:
                self.start_project()
            except CcbdClientError as exc:
                assert 'history_changed' in str(exc), str(exc)
                assert self.checkpoint(WORKER)['checkpoint'] == bad
            else:
                raise AssertionError('a corrupt native checkpoint started')
            finally:
                atomic_write_json(path, saved)
        if interrupt:
            def interrupt_before_commit(target, payload):
                if target == path and 'replacement_binding' not in payload:
                    raise OSError('injected sidecar publication interruption')
                atomic_write_json(target, payload)

            with patch.object(restart, 'atomic_write_json', side_effect=interrupt_before_commit):
                try:
                    self.start_project()
                except CcbdClientError:
                    assert 'replacement_binding' in self.checkpoint(WORKER)
                else:
                    raise AssertionError('an interrupted native checkpoint commit succeeded')
        try:
            self.start_project()
        except CcbdClientError as exc:
            namespace = self.app.project_namespace
            raise AssertionError((
                str(exc), namespace._last_materialized_agent_panes,
                self.checkpoint(WORKER)['binding'],
                self.tmux('list-panes', '-a', '-F',
                          '#{pane_id}|#{pane_dead}|#{@ccb_agent}|#{@ccb_session_id}|#{@ccb_namespace_epoch}'),
            )) from exc
        assert self.launches[WORKER] == launch_id, self.launch_record()
        assert self.checkpoint(WORKER)['checkpoint'] == history
        assert 'replacement_binding' not in self.checkpoint(WORKER)
        self.assert_sleeping_pane()
        assert not self.probe(WORKER)
        self.assert_frame(retained_frame)

    def assert_sleeping_pane(self):
        saved = self.checkpoint(WORKER)
        dead = self.tmux('display-message', '-p', '-t', self.panes[WORKER], '#{pane_dead}')
        assert dead == ('0' if saved.get('terminal_pid') else '1'), saved['phase']
        if saved.get('terminal_pid'):
            binding = self.workers[WORKER]._binding()
            assert binding.terminal_status()['phase'] == 'parked'

    def rebuild_running_namespace(self, session_id):
        n = WORKER
        slept = self.manual('sleep', n)
        assert slept['state'] == 'hibernated' and slept['last_result'] == 'ok', slept
        frame = self.screen()
        launch = self.launches[n]
        old_server = self.tmux('display-message', '-p', '-t', self.panes[n], '#{pid}')
        self.tmux('kill-server')
        if self.launch_record().get('omp_pane_terminal'):
            self.rebuild_narrow_pane()
            self.assert_clipped_frame(frame)
        else:
            self.start_project()
            self.assert_frame(frame)
        assert self.tmux('display-message', '-p', '-t', self.panes[n], '#{pid}') != old_server
        assert self.launches[n] == launch and not self.probe(n)
        woke = self.manual('wake', n)
        if woke['last_result'] != 'ok':
            self.diagnose('wake after rebuilding the private tmux server')
        assert woke['state'] == 'resident' and woke['last_result'] == 'ok', woke
        assert self.probe(n)['session_id'] == session_id
        self.stage('lost tmux server rebuilt from sealed frame while daemon stayed mounted')

    def rebuild_narrow_pane(self):
        from provider_backends.residency.native_pane import NativePane

        replace_placeholder = NativePane.replace_placeholder

        def narrow_before_paint(binding, path):
            binding._tmux('resize-window', '-t', binding.runtime.pane_id, '-x', '60')
            replace_placeholder(binding, path)

        with patch.object(NativePane, 'replace_placeholder', narrow_before_paint):
            self.start_project()

    def assert_clipped_frame(self, frame):
        width = int(self.tmux('display-message', '-p', '-t', self.panes[WORKER], '#{pane_width}'))
        assert width < self.checkpoint(WORKER)['frame']['cols']
        before = visible_cells(frame)
        after = visible_cells(self.screen())
        checked = 0
        for old_row, new_row in zip(before, after):
            expected = old_row[:width]
            prompt = ''.join(cell[0] for cell in expected).strip()
            if any(marker in prompt for marker in ('legacy-', 'local confirmation')):
                assert new_row[:len(expected)] == expected
                checked += 1
        assert checked > 0

    def ended_wake_row(self, name=WORKER):
        """The panel row of one wake once it stopped pending, whoever typed or asked for it."""
        rows = self.client.request('project_residency', {'action': 'status'})['agents']
        row = next((item for item in rows if item['name'] == name), {})
        return row if row.get('last_action') == 'wake' and not row.get('pending') else None

    def blocked_keyboard_wake(self, name=WORKER):
        """The ended panel row of the wake typed input requested when it was refused."""
        row = self.ended_wake_row(name)
        return row if row is not None and row.get('last_result') == 'blocked' else None

    def assert_attached_sleep(self, session_id, marker):
        from provider_backends.residency.native_pane import exited

        name = WORKER
        with self.attached_terminal() as keyboard:
            self.wait('OMP editor ready for attached sleep', self.ready_to_sleep)
            pane = self.panes[name]
            pid = self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}')
            self.set_idle(name, 1)
            try:
                self.wait('Auto slept OMP with its tmux client attached', lambda: self.state(name) == 'hibernated')
            finally:
                self.set_idle(name, self.idle)
            saved = self.checkpoint(name)
            assert str(saved['terminal_pid']) == pid and exited(saved['ancestry'])
            self.assert_frame(saved['frame']['screen'])

            draft = 'OMP draft entered in parked terminal'
            offset = self.events[name].stat().st_size
            os.write(keyboard, draft.encode() + b'\r')
            self.wait('the keyboard wake handed OMP its unsent draft',
                      lambda: self.native(name).get('draft_sha256') == digest(draft))
            assert not self.workers[name]._binding().terminal_status()['pending_input']
            tokens = ['attached-omp-first-ask', 'attached-omp-second-ask']
            turns = [self.loop.expect(name, token) for token in tokens]
            self.ask(tokens[0])
            self.wait('first OMP ask is queued behind the draft', lambda: any(
                job.request.body == tokens[0] and job.status.value == 'accepted'
                for job in self.app.dispatcher._job_store.list_agent(name)
            ))
            self.ask(tokens[1])
            assert all(not turn.requests for turn in turns)
            self.press(name, 'C-u')
            for turn in turns:
                self.wait('queued ask reached the original OMP session', lambda: turn.state == 'open')
                assert marker in turn.primary.shape.raw and draft not in turn.primary.shape.raw
                turn.release.set()
            self.wait('both OMP asks completed', lambda: len({
                job.request.body for job in self.app.dispatcher._job_store.list_agent(name)
                if job.request.body in tokens and job.status.value == 'completed'
            }) == 2)
            assert [item.turn.marker for item in self.loop.history(name, 'task')][-2:] == tokens
            assert self.probe(name)['session_id'] == session_id
            assert self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}') == pid
            woke_instances = {event['runtime_instance_id'] for event in self.events_since(name, offset)
                              if event['type'] == 'extension_ready'}
            assert len(woke_instances) == 1

    def assert_frame(self, retained_frame):
        before = visible_cells(retained_frame)[:-1]
        after = visible_cells(self.screen())[:-1]
        assert after[:len(before)] == before and not any(after[len(before):]), (
            self.checkpoint(WORKER)['frame']['cols'], self.checkpoint(WORKER)['frame']['rows'],
            self.tmux('display-message', '-p', '-t', self.panes[WORKER], '#{pane_width}x#{pane_height}'),
        )

    def ready_to_sleep(self):
        runtime = self.app.registry.get(WORKER)
        if runtime is None or runtime.state.value != 'idle' or not runtime.dispatch_idle_since:
            return False
        probe = self.probe(WORKER)
        return probe.get('ingress_ready') and probe.get('terminal_input_quiet', True)

    def screen(self):
        return subprocess.check_output(
            [*self.base, 'capture-pane', '-p', '-e', '-N', '-t', self.panes[WORKER]],
            cwd=self.root, text=True, timeout=4,
        )

    @contextmanager
    def attached_terminal(self):
        pane = self.panes[WORKER]
        target = self.tmux('display-message', '-p', '-t', pane, '#{session_id}')
        self.tmux('select-pane', '-t', pane)
        master, slave = pty.openpty()
        try:
            termios.tcsetwinsize(slave, (33, 120))
            with subprocess.Popen([*self.base, 'attach-session', '-t', target], cwd=self.root,
                                  stdin=slave, stdout=slave, stderr=slave) as client:
                try:
                    self.wait('tmux client attached', lambda: int(
                        self.tmux('display-message', '-p', '-t', pane, '#{session_attached}')
                    ))
                    yield master
                finally:
                    if client.poll() is None:
                        client.kill()
        finally:
            os.close(master)
            os.close(slave)

    def wake_from_attached_terminal(self, session_id):
        pane = self.panes[WORKER]
        target = self.tmux('display-message', '-p', '-t', pane, '#{session_id}')
        self.tmux('select-pane', '-t', pane)
        master, terminal = pty.openpty()
        try:
            termios.tcsetwinsize(terminal, (33, 120))
            with subprocess.Popen(
                [*self.base, 'attach-session', '-t', target], cwd=self.root,
                stdin=terminal, stdout=terminal, stderr=terminal,
            ) as client:
                try:
                    self.wait('foreground tmux client attached',
                              lambda: int(self.tmux('display-message', '-p', '-t', pane, '#{session_attached}')))
                    os.write(master, b'\x02W')

                    def awake():
                        if select.select([master], [], [], 0)[0]:
                            os.read(master, 65536)
                        if self.state(WORKER) != 'resident':
                            return None
                        rows = self.client.request('project_residency', {'action': 'status'})['agents']
                        row = next(item for item in rows if item['name'] == WORKER)
                        if row.get('pending') or row.get('last_result') != 'ok':
                            return None
                        live = self.probe(WORKER)
                        observed = self.native(WORKER)
                        if live.get('ingress_ready') and live.get('pid') == observed.get('pid'):
                            return observed
                        return None

                    observed = self.wait('tmux prefix W woke the native editor', awake, timeout=60)
                    assert observed['session_id'] == session_id and observed['draft_sha256'] == digest('')
                finally:
                    if client.poll() is None:
                        client.kill()
        finally:
            os.close(terminal)
            os.close(master)
        self.wait('foreground tmux client detached',
                  lambda: self.tmux('display-message', '-p', '-t', pane, '#{session_attached}') == '0')


if __name__ == '__main__':
    isolated_run(LegacyRestart)
