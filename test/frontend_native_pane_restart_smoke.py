"""Exercise real Claude or Codex native editors with a private project and tmux."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from unittest.mock import patch

from omp_cross_release_restart_smoke import CrossReleaseRestart
from omp_worker_fixture import WORKER, isolated_run
from opencode_native_pane_restart_smoke import OpenCodeRestart
from ccbd.services.dispatcher_runtime.residency_runtime.workers import NativeBusy
from provider_backends.residency.native_pane import exited
from provider_core.pathing import session_filename_for_agent
from residency_loopback import Loopback
import residency_models


class ClaudeRestart(OpenCodeRestart):
    provider = 'claude'
    worker = False
    stop_asleep = False
    auto_permission = True

    def write_config(self, **kwargs):
        target = self.root / '.ccb/ccb.config'
        target.parent.mkdir(exist_ok=True)
        lines = [f'cmd; alpha:{self.provider},beta:{self.provider}', '[residency]', 'default_mode = "always"']
        for name in self.names:
            options = residency_models.config(self.provider, name, self.model.url(name))
            args = ['--tools', 'Read', '--model', 'claude-sonnet-4-6']
            lines.extend((f'[agents.{name}]', 'startup_args = ' + json.dumps(args), f'[agents.{name}.env]'))
            env = {**options['env'], 'IS_SANDBOX': '1', 'CCB_PYTHON': sys.executable}
            if self.worker and name == WORKER:
                env['CCB_RESIDENCY'] = 'auto'
            for key, value in env.items():
                lines.append(f'{key} = {json.dumps(value)}')
            self.model.declare(name, options['protocol'])
        target.write_text('\n'.join(lines) + '\n')
        self.auto_config = target.read_text().replace('"always"', '"auto"')
        from project_command_trust import approve_project_commands

        approve_project_commands(self.root)

    def launch_record_path(self):
        return self.app.paths.ccb_dir / session_filename_for_agent(self.provider, WORKER)

    def start_project(self):
        result = self.client.request('start', {'restore': True, 'auto_permission': self.auto_permission})
        assert set(result['started']) == set(self.names), result
        for name in self.names:
            runtime = self.app.registry.get(name)
            self.panes[name] = pane = runtime.pane_id
            path = self.app.paths.ccb_dir / session_filename_for_agent(self.provider, name)
            record = json.loads(path.read_bytes())
            self.launches[name] = record['ccb_session_id']
            self.owners[name] = int(self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}'))
        self.assert_private_server()

    def run(self):
        loop = self.model = Loopback()
        loop.install(residency_models)
        source = self.root / '.claude'
        source.mkdir()
        (source / 'settings.json').write_text('{}')
        auth = source / '.credentials.json'
        auth.write_text('{}')
        auth.chmod(0o600)
        trust = self.root / '.claude.json'
        trust.write_text(json.dumps({'hasCompletedOnboarding': True, 'customApiKeyResponses': {'approved': ['local']}}))
        original = {path: self.file_fingerprint(path) for path in (source / 'settings.json', auth)}
        self.write_config()
        try:
            self.round_trip(loop)
            assert all(self.file_fingerprint(path) == fingerprint for path, fingerprint in original.items())
        finally:
            self.unmount()
            self.cleanup()
            loop.shutdown()
            loop.server_close()

    def editor_empty(self):
        from provider_execution.draft_observation import inspect_screen
        from terminal_runtime.tmux_backend import TmuxBackend

        pane = TmuxBackend(socket_path=self.sock).capture_composer(self.panes[WORKER])
        return inspect_screen(self.provider, pane, binding=pane['binding']).state == 'empty'

    def diagnose(self, label):
        super().diagnose(label)
        if WORKER not in self.workers:
            return
        try:
            binding = self.workers[WORKER]._binding()
            if saved := self.checkpoint(WORKER):
                print('retained phase', saved['phase'], 'owners exited', exited(saved['ancestry']))
                print('checkpoint matches', binding.checkpoint(saved['checkpoint']) == saved['checkpoint'])
                print('terminal status', binding.terminal_status())
            print('native probe evidence', binding.native('interactive_probe'))
        except Exception as exc:
            print('native probe refused', type(exc).__name__, str(exc))
        if self.provider == 'codex':
            from provider_backends.codex.runtime_artifacts import codex_runtime_artifact_layout
            artifacts = codex_runtime_artifact_layout(self.app.paths.agent_provider_runtime_dir(WORKER, 'codex'))
            for path in (artifacts.app_server_stdout_log, artifacts.app_server_stderr_log):
                if path.exists():
                    print(path.name, path.read_text()[-1200:])
            print('Codex pane title', self.tmux('display-message', '-p', '-t', self.panes[WORKER], '#{pane_title}'))
        from provider_execution.draft_observation import inspect_screen
        from terminal_runtime.tmux_backend import TmuxBackend

        capture = TmuxBackend(socket_path=self.sock).capture_composer(self.panes[WORKER])
        print('editor observation', inspect_screen(self.provider, capture, binding='fixture').reason,
              capture['cursor_x'], capture['cursor_y'], capture['blocked'])
        print('pane tail', self.screen()[-3800:])

    def manual(self, action, name):
        result = super().manual(action, name)
        if result.get('reason') == 'sleep_not_confirmed':
            self.diagnose('sleep not confirmed')
        return result

    def finish_onboarding(self):
        if self.provider == 'claude':
            for name in self.names:
                view = "\n".join(self.frame(name))
                if ('Syntax theme:' in view or 'trust this folder' in view.lower()
                        or 'Press Enter to continue' in view):
                    self.press(name, 'Enter')
                elif 'Yes, I accept' in view and 'No, exit' in view:
                    self.press(name, 'Down')
                    self.press(name, 'Enter')
        return self.editor_empty()

    def round_trip(self, model):
        from ccbd.supervision.recovery_transitions import RECOVERY_STABILITY_WINDOW_S

        if self.worker:
            return self.migrate_worker(model)
        self.mount()
        if self.provider == 'claude':
            for name in self.names:
                if 'Syntax theme:' in '\n'.join(self.frame(name)):
                    self.press(name, 'Enter')
        self.wait(f'old {self.provider} editor ready', self.finish_onboarding, timeout=40)
        seed = f'legacy-{self.provider}-context-cedar-river'
        model.expect(WORKER, seed)
        self.type(WORKER, seed)
        self.wait('legacy editor contains seed', lambda: seed in self.screen())
        self.press(WORKER, 'Enter')
        self.wait('legacy native model completed its turn', lambda: model.history(WORKER, 'task') and self.editor_empty())
        key = f'{self.provider}_session_id'
        def old_session():
            launch = self.launch_record()
            if self.provider == 'claude':
                from provider_backends.claude.interactive_residency import exact_previous

                return exact_previous(launch, projects=Path(launch['claude_projects_root']),
                                      cwd=Path(launch['work_dir']).resolve())
            return launch.get(key)
        previous = self.wait('the exact old native session is bound', old_session, timeout=35)
        self.stop_project()
        self.save_auto()
        self.mount()
        assert self.launch_record().get(f'{self.provider}_pane_terminal'), self.launch_record().get('start_cmd', '').split()[0]
        self.wait('ordinary native session ready after migration',
                  lambda: self.probe(WORKER).get('session_id') == previous and self.ready_to_sleep(),
                  timeout=RECOVERY_STABILITY_WINDOW_S + 30)
        self.assert_attached_paths(previous, seed, model)
        self.rebuild_running_namespace(previous)
        self.wait('restored editor settled before project stop', self.ready_to_sleep)
        parked = self.manual('sleep', WORKER)
        assert parked['last_result'] == 'ok', parked
        self.assert_corrupt_stop_refused()
        self.restart_asleep(self.screen(), corrupt=True)
        self.wake_from_attached_terminal(previous)

    def migrate_worker(self, model):
        from provider_backends.residency.worker_handoff import handoff_path

        name = WORKER
        self.mount()
        assert self.launch_record().get('ccb_worker_mode') == 'auto'
        seed = f'legacy-{self.provider}-worker-context'
        model.expect(name, seed)
        self.ask(seed)
        self.wait('legacy worker completed its model turn', lambda: any(
            job.request.body == seed and job.status.value == 'completed'
            for job in self.app.dispatcher._job_store.list_agent(name)
        ), timeout=50)
        if self.stop_asleep:
            self.wait('legacy worker settled for sleep', lambda: self.probe_worker_idle(name))
            result = self.manual('sleep', name)
            assert result['last_result'] == 'ok', result
        self.stop_project()
        path = handoff_path(self.app.paths, name, self.provider)
        handoff = json.loads(path.read_bytes())
        sid = handoff['checkpoint']['session_id']
        assert handoff['guard_checkpoint']['session_id'] == sid
        self.save_auto()
        self.mount()
        assert 'ccb_worker_mode' not in self.launch_record()
        assert self.checkpoint(name)['checkpoint']['session_id'] == sid and not path.exists()
        self.assert_sleeping_pane()
        assert not self.screen().strip()
        task = f'{self.provider}-resume'
        model.expect(name, task)
        self.ask(task)
        job = self.wait('ask completed in the original migrated worker session', lambda: next((
            job
            for job in self.app.dispatcher._job_store.list_agent(name)
            if job.request.body == task and job.status.value == 'completed'
        ), None), timeout=45)
        after = self.wait('original native editor became idle', lambda: self.ready_to_sleep() and self.probe(name))
        assert after['session_id'] == sid
        calls = [call for call in model.history(name, 'task') if task in call.markers]
        assert any(seed in call.seen for call in calls)
        self.assert_native_turns(after, {job.job_id: task})
        slept = self.manual('sleep', name)
        assert slept['last_result'] == 'ok', slept
        saved = self.checkpoint(name)
        assert exited(saved['ancestry']) and saved['checkpoint']['session_id'] == sid
        self.assert_sleeping_pane()
        self.assert_frame(saved['frame']['screen'])
        woke = self.manual('wake', name)
        assert woke['last_result'] == 'ok', woke
        resumed = self.probe(name)
        assert resumed['session_id'] == sid and resumed['runtime_instance_id'] != after['runtime_instance_id']

    def assert_native_turns(self, probe, tasks):
        from omp_worker_fixture import records

        if self.provider == 'codex':
            from provider_backends.codex.comm_runtime.log_entries import extract_user_message

            turns = [extract_user_message(entry) for entry in records(probe['session_path'])
                     if entry.get('type') == 'response_item']
        else:
            turns = [json.dumps(entry['message']['content']) for entry in records(probe['session_path'])
                     if entry.get('type') == 'user' and entry.get('message')]
        for job_id, token in tasks.items():
            count = sum(f'CCB_REQ_ID: {job_id}' in turn and token in turn for turn in turns if turn)
            assert count == 1, (self.provider, job_id, count)

    def probe_worker_idle(self, name):
        from ccbd.services.dispatcher_runtime.residency_runtime.managed import Binding, status_of

        try:
            binding = Binding(self.app.dispatcher, name)
            status = status_of(binding, binding.call('status'))
        except (OSError, RuntimeError):
            return False
        return status['phase'] == 'resident' and status['probe']['idle'] and status['checkpoint']

    def assert_busy_refused(self, model):
        token = f'active-{self.provider}-native-editor'
        model.expect(WORKER, token)
        model.release.clear()
        try:
            self.type(WORKER, token)
            self.wait('the active prompt reached the native editor', lambda: token in self.screen())
            self.press(WORKER, 'Enter')
            self.wait('the native CLI has a held model turn', lambda: any(
                token in call.markers for call in model.history(WORKER, 'task')
            ))
            refused = self.manual('sleep', WORKER)
            assert refused['last_result'] == 'blocked' and self.checkpoint(WORKER) is None, refused
        finally:
            model.release.set()
        self.wait('native model returned after sleep refusal', self.ready_to_sleep)

    def assert_attached_paths(self, session, seed, model):
        name = WORKER
        with self.attached_terminal() as keyboard:
            self.assert_busy_refused(model)
            before = self.wait('editor ready with attached terminal', lambda: self.ready_to_sleep() and self.probe(name))
            marker = f'{self.provider} draft left unsent'
            self.type(name, marker)
            self.wait('the native editor holds the draft', lambda: marker in self.screen())
            refused = self.manual('sleep', name)
            assert refused['last_result'] == 'blocked' and marker in self.screen(), refused
            self.press(name, 'C-u')
            self.wait('native input settled again', self.ready_to_sleep)
            self.set_idle(name, 1)
            try:
                self.wait('Auto parked the attached native pane', lambda: self.state(name) == 'hibernated', timeout=20)
            finally:
                self.set_idle(name, self.idle)
            saved = self.checkpoint(name)
            pane_pid = saved['terminal_pid']
            assert exited(saved['ancestry']) and saved['checkpoint']['session_id'] == session
            self.assert_sleeping_pane()
            self.assert_frame(saved['frame']['screen'])

            tokens = [f'restored-native-{self.provider}-first', f'restored-native-{self.provider}-second']
            model.expect(name, *tokens, marker)
            pre_wake = model.history(name, 'task')
            slot = self.workers[name]
            confirm = slot._confirm_wake
            allow_confirmation = Event()

            def defer_confirmation(binding, saved):
                if not allow_confirmation.is_set():
                    raise NativeBusy('wake_in_progress')
                return confirm(binding, saved)

            with patch.object(slot, '_confirm_wake', defer_confirmation):
                os.write(keyboard, marker.encode() + b'\r')
                self.wait('typing alone starts the native CLI', lambda: slot._binding().terminal_status()['phase'] == 'waking')
                assert slot._binding().terminal_status()['pending_input']
                self.ask(tokens[0])
                self.ask(tokens[1])
                allow_confirmation.set()
                self.wait('the resumed editor has the unsent text', lambda: marker in self.screen()
                          and self.probe(name).get('session_id') == session and self.checkpoint(name) is None, timeout=45)
            assert model.history(name, 'task') == pre_wake
            assert self.tmux('display-message', '-p', '-t', self.panes[name], '#{pane_pid}') == str(pane_pid)
            self.press(name, 'C-u')
            def completed_jobs():
                jobs = {job.job_id: job.request.body for job in self.app.dispatcher._job_store.list_agent(name)
                        if job.request.body in tokens and job.status.value == 'completed'}
                return jobs if len(jobs) == 2 else None

            jobs = self.wait('both asks completed in the same native session', completed_jobs, timeout=40)
            results = model.history(name, 'task')[len(pre_wake):]
            assert [call.markers for call in results] == [(token,) for token in tokens]
            assert all(seed in call.seen and marker not in call.seen for call in results)
            after = self.wait('native editor confirmed after the queued turn',
                              lambda: self.probe(name) if self.ready_to_sleep() else None)
            assert after['runtime_instance_id'] != before['runtime_instance_id']
            self.assert_native_turns(after, jobs)


class CodexRestart(ClaudeRestart):
    provider = 'codex'
    auto_permission = False
    fixture_api_key = 'ccb-codex-residency-fixture'

    def start_project(self):
        super().start_project()
        record = self.launch_record()
        if record.get('codex_pane_terminal'):
            assert self.fixture_api_key not in json.dumps(record)

    def assert_attached_paths(self, session, seed, model):
        if not self.workers[WORKER]._binding().app_server:
            return super().assert_attached_paths(session, seed, model)

        from provider_backends.codex.interactive_residency import LinuxSource, _read_pid_owner

        artifacts = self.workers[WORKER]._binding().artifacts
        original = LinuxSource.children
        # Hold an exited child in /proc and inject it into the app-server's
        # child list, as on a real wake where Codex has not reaped a Git helper.
        zombie = subprocess.Popen(['true'])
        try:
            os.waitid(os.P_PID, zombie.pid, os.WEXITED | os.WNOWAIT)

            def children(source, pid):
                children = original(source, pid)
                owner = _read_pid_owner(artifacts.app_server_pid)
                if owner is not None and pid == owner.pid:
                    return [*children, zombie.pid]
                return children

            with patch.object(LinuxSource, 'children', children):
                super().assert_attached_paths(session, seed, model)
        finally:
            zombie.wait()

    def round_trip(self, model):
        super().round_trip(model)
        binding = self.workers[WORKER]._binding()
        title = binding.terminal_status()['child_title']
        assert title
        self.type(WORKER, '/new')
        self.press(WORKER, 'Enter')
        self.wait('new Codex thread selected', lambda: (
            (current := binding.terminal_status()['child_title']) and current != title and self.editor_empty()
        ))
        from provider_backends.residency.native_pane import NativeConflict

        def selection_refused():
            try:
                binding.native('interactive_probe')
            except NativeConflict as exc:
                return exc.reason == 'session_conflict'
            return False

        self.wait('previous Codex thread no longer matches the pane', selection_refused)
        refused = self.manual('sleep', WORKER)
        assert refused['last_result'] == 'blocked' and refused['reason'] == 'session_conflict', refused
        assert not self.checkpoint(WORKER)

    def write_config(self, **kwargs):
        target = self.root / '.ccb/ccb.config'
        target.parent.mkdir(exist_ok=True)
        lines = ['cmd; alpha:codex,beta:codex', '[residency]', 'default_mode = "always"']
        for name in self.names:
            self.model.declare(name, residency_models.PROTOCOLS[self.provider])
            lines.extend((f'[agents.{name}.env]', 'OPENAI_API_KEY = ' + json.dumps(self.fixture_api_key)))
            if self.worker and name == WORKER:
                lines.append('CCB_RESIDENCY = "auto"')
        target.write_text('\n'.join(lines) + '\n')
        self.auto_config = target.read_text().replace('"always"', '"auto"')
        from project_command_trust import approve_project_commands

        approve_project_commands(self.root)

    def run(self):
        loop = self.model = Loopback()
        loop.install(residency_models)
        home = self.root / '.codex'
        home.mkdir()
        source = home / 'config.toml'
        source.write_text(residency_models.codex_config(loop.url(WORKER) + '/v1') + (
            'env_key = "OPENAI_API_KEY"\nrequires_openai_auth = false\nsupports_websockets = false\n'
            f'[projects."{self.root}"]\ntrust_level = "trusted"\n'
        ))
        original = self.file_fingerprint(source)
        self.write_config()
        try:
            self.round_trip(loop)
            assert self.file_fingerprint(source) == original
        finally:
            self.unmount()
            self.cleanup()
            loop.shutdown()
            loop.server_close()


class HistoricalCodexRestart(CrossReleaseRestart, CodexRestart):
    pass


class HistoricalClaudeRestart(CrossReleaseRestart, ClaudeRestart):
    pass


if __name__ == '__main__':
    args = sys.argv[1:]
    probe = CodexRestart if '--codex' in args else ClaudeRestart
    for arg in args[:]:
        if arg.startswith('--from='):
            probe = HistoricalCodexRestart if '--codex' in args else HistoricalClaudeRestart
            probe.source_ref = arg.split('=', 1)[1]
            args.remove(arg)
            break
    probe.worker = '--worker' in args or '--sleeping-worker' in args
    probe.stop_asleep = '--sleeping-worker' in args
    if probe.worker and issubclass(probe, CrossReleaseRestart):
        raise SystemExit('--from currently supports ordinary historical panes')
    if '--auto-permission' in args:
        probe.auto_permission = True
    parsed = {'--codex', '--worker', '--sleeping-worker', '--auto-permission'}
    isolated_run(probe, [arg for arg in args if arg not in parsed])
