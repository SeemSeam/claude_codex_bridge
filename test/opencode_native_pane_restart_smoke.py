"""Open ordinary OpenCode history through the CCB sleep and restart lifecycle."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
from unittest.mock import patch
import sys
import threading
import uuid

from omp_legacy_restart_smoke import LegacyRestart
from omp_worker_fixture import WORKER, digest, isolated_run
from ccbd.socket_client import CcbdClientError
from provider_backends.opencode.interactive_residency import exact_session
from provider_core.pathing import session_filename_for_agent
from residency_loopback import Loopback
import residency_models
from storage.atomic import atomic_write_json


class OpenCodeRestart(LegacyRestart):
    provider = 'opencode'

    def write_config(self, **kwargs):
        del kwargs
        target = self.root / '.ccb/ccb.config'
        target.parent.mkdir(exist_ok=True)
        target.write_text('cmd; alpha:opencode,beta:opencode\n[residency]\ndefault_mode = "always"\n')
        self.auto_config = target.read_text().replace('"always"', '"auto"')
        from project_command_trust import approve_project_commands

        approve_project_commands(self.root)

    def start_project(self):
        result = self.client.request('start', {'restore': True, 'auto_permission': False})
        assert set(result['started']) == set(self.names), result
        for name in self.names:
            runtime = self.app.registry.get(name)
            self.panes[name] = pane = runtime.pane_id
            sidecar = self.app.paths.ccb_dir / session_filename_for_agent('opencode', name)
            record = json.loads(sidecar.read_bytes())
            self.launches[name] = record['ccb_session_id']
            pid = self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}')
            assert pid
            self.owners[name] = int(pid)
        self.assert_private_server()

    def native(self, name):
        state = self.probe(name) if name in self.workers and name == WORKER else {}
        return {**state, 'draft_sha256': digest('')} if state.get('ingress_ready') else state

    def run(self):
        self.write_config()
        model = Loopback()
        model.install(residency_models)
        self.model = model
        for name in self.names:
            model.declare(name, residency_models.PROTOCOLS['opencode'])
        from storage.paths import PathLayout

        layout = PathLayout(self.root)
        source = self.root / 'fixture-opencode.json'
        source.write_text(json.dumps(residency_models.opencode_config(model.url(WORKER) + '/v1')))
        for name in self.names:
            config = layout.agent_provider_state_dir(name, 'opencode') / 'config/opencode/opencode.json'
            config.parent.mkdir(parents=True)
            config.write_text(json.dumps(residency_models.opencode_config(model.url(name) + '/v1')))
        auth = self.root / '.local/share/opencode/auth.json'
        auth.parent.mkdir(parents=True)
        auth.write_text('{"fixture":{"type":"api","key":"isolated-only"}}')
        auth.chmod(0o600)
        original = {path: self.file_fingerprint(path) for path in (source, auth)}
        try:
            self.round_trip(model)
            assert all(self.file_fingerprint(path) == fingerprint for path, fingerprint in original.items())
        finally:
            self.unmount()
            self.cleanup()
            model.shutdown()
            model.server_close()

    def diagnose(self, label):
        super().diagnose(label)
        sender = self.app.dispatcher._execution_service
        for job_id, item in list(sender._active.items()):
            print('submission', job_id, item.agent_name, dict(
                awaiting_native=bool(item.runtime_state.get('native_pending_prompt')),
                native_dispatch=(item.diagnostics or {}).get('native_dispatch'),
                snapshot_session=(item.runtime_state.get('state') or {}).get('session_id'),
            ), flush=True)
        print('OpenCode model calls', [(call.actor, call.kind, call.markers) for call in self.model.history()], flush=True)

    def round_trip(self, model):
        self.mount()
        before = self.launch_record()
        assert not before.get('opencode_native_residency')
        self.wait('legacy OpenCode editor has the local model', lambda: 'Fixture' in self.screen())
        seed = 'legacy-opencode-' + uuid.uuid4().hex[:8]
        model.expect(WORKER, seed)
        self.type(WORKER, seed)
        self.wait('old OpenCode received seed', lambda: seed in self.screen())
        self.press(WORKER, 'Enter')
        self.wait('old OpenCode completed the seed turn', lambda: 'local confirmation' in self.screen())
        session = exact_session(Path(before['opencode_data_home']), Path(before['work_dir']).resolve())
        self.stop_project(self.owners[WORKER])

        self.save_auto()
        self.mount()
        launch = self.launch_record()
        assert launch['opencode_native_residency'] and launch['opencode_session_id'] == session
        self.wait('same OpenCode native editor after migration',
                  lambda: self.probe(WORKER).get('ingress_ready') and seed in self.screen())
        self.assert_sleep_paths(seed, session, model)

    def save_auto(self):
        from cli.services.config_ui import _apply_candidate, _config_payload

        config = self.root / '.ccb/ccb.config'
        status, result = _apply_candidate(
            {'text': self.auto_config, 'expected_digest': _config_payload(config)['digest']},
            config_path=config, project_root=self.root, path_layout=self.app.paths, mutation_lock=threading.Lock(),
        )
        assert status == 200 and result['saved'], result
        self.stage('configuration panel saved project Auto')

    def assert_sleep_paths(self, seed, session, model):
        draft = 'open-code-draft-do-not-submit'
        self.type(WORKER, draft)
        self.wait('OpenCode native draft', lambda: self.probe(WORKER).get('reason') == 'editor_draft')
        refused = self.manual('sleep', WORKER)
        assert refused['last_result'] == 'blocked' and refused['reason'] == 'editor_draft', refused
        self.press(WORKER, 'C-u')
        self.wait('OpenCode editor clear and terminal input quiet', self.ready_to_sleep)
        slept = self.manual('sleep', WORKER)
        assert slept['last_result'] == 'ok', slept
        checkpoint = self.checkpoint(WORKER)
        assert checkpoint['checkpoint']['session_id'] == session and seed in checkpoint['frame']['screen']
        self.assert_corrupt_stop_refused()
        self.assert_sleeping_pane()
        frame = self.screen()
        self.stop_project()
        self.mount()
        self.assert_frame(frame)
        self.tmux('kill-server')
        # Heartbeat may clear active_pane_id when the new tmux server
        # recycles the old pane number before the start commits its binding.
        from agents.models import AgentState

        rt = self.app.registry.get(WORKER)
        self.app.registry.upsert_authority(replace(
            rt, state=AgentState.DEGRADED, active_pane_id=None, pane_state='foreign', health='pane-foreign',
        ))
        self.rebuild_narrow_pane()
        self.assert_clipped_frame(frame)
        self.assert_failed_wake_keeps_frame(self.screen())
        self.wake_from_attached_terminal(session)
        self.assert_attached_sleep(seed, session, model)
        slot = self.workers[WORKER]
        slot.idle_s, slot.probe_interval = 2, 0.2
        self.wait('Auto put the idle OpenCode pane to sleep', lambda: self.state(WORKER) == 'hibernated',
                  timeout=110)
        slot.idle_s = self.idle
        woke = self.manual('wake', WORKER)
        assert woke['last_result'] == 'ok' and self.probe(WORKER)['session_id'] == session, woke

    def assert_attached_sleep(self, seed, session, model):
        from provider_backends.residency.native_pane import exited

        name = WORKER
        with self.attached_terminal() as keyboard:
            self.wait('OpenCode editor ready for attached sleep', self.ready_to_sleep)
            pane = self.panes[name]
            pid = self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}')
            self.set_idle(name, 1)
            try:
                self.wait('Auto slept OpenCode with its tmux client attached', lambda: self.state(name) == 'hibernated')
            finally:
                self.set_idle(name, self.idle)
            saved = self.checkpoint(name)
            assert str(saved['terminal_pid']) == pid and exited(saved['ancestry'])
            self.assert_frame(saved['frame']['screen'])
            draft = 'OpenCode draft entered in parked terminal'
            os.write(keyboard, draft.encode() + b'\r')
            self.wait('the keyboard wake handed OpenCode its unsent draft', lambda: (
                self.probe(WORKER).get('reason') == 'editor_draft' and draft in self.screen()
            ), timeout=40)
            self.ask_after_sleep(seed, session, model, draft, buffered=True)
            assert self.tmux('display-message', '-p', '-t', pane, '#{pane_pid}') == pid

    def assert_failed_wake_keeps_frame(self, frame):
        from provider_backends.opencode.interactive_residency import InteractiveOpenCode

        before = self.checkpoint(WORKER)
        with patch.object(InteractiveOpenCode, '_native_command', return_value='exit 7'):
            failed = self.manual('wake', WORKER)
        assert failed['last_result'] == 'blocked' and failed['reason'] == 'wake_failed', failed
        after = self.checkpoint(WORKER)
        assert after['phase'] == 'hibernated' and after['checkpoint'] == before['checkpoint']
        assert after['sleep_pane_pid'] == before['sleep_pane_pid']
        self.assert_frame(frame)

    def busy_probe(self):
        probe = self.probe(WORKER)
        return probe if probe.get('reason') == 'native_busy' else None

    def ask_after_sleep(self, seed, session, model, draft, *, buffered=False):
        tokens = ['wake-opencode-' + uuid.uuid4().hex[:8] for _ in range(2)]
        model.expect(WORKER, *tokens, draft, seed)
        model.release.clear()
        pre_wake_calls = model.history(WORKER, 'task')
        try:
            self.ask(tokens[0])
            if not buffered:  # the attached pane is woken by its typing alone; an explicit wake could only mask it
                panel = self.client.request('project_residency', {'action': 'wake', 'agent': WORKER})
                assert panel['status'] == 'accepted', panel
            self.ask(tokens[1])
            if buffered:
                self.wait('OpenCode reopened with the unsent draft', lambda: (
                    self.probe(WORKER).get('reason') == 'editor_draft' and draft in self.screen()
                ), timeout=40)
                assert model.history(WORKER, 'task') == pre_wake_calls
                assert not self.workers[WORKER]._binding().terminal_status()['pending_input']
                self.press(WORKER, 'C-u')
            self.wait('OpenCode ask reached native model', lambda: any(
                tokens[0] in call.markers for call in model.history(WORKER, 'task')
            ), timeout=40)
            before = self.wait('OpenCode reports a busy native turn', lambda: self.busy_probe())
            refused = self.manual('sleep', WORKER)
            assert refused['last_result'] == 'blocked', refused
            assert not any(tokens[1] in call.markers for call in model.history(WORKER, 'task'))
        finally:
            model.release.set()
        self.wait('both OpenCode asks completed', lambda: len({
            job.request.body for job in self.app.dispatcher._job_store.list_agent(WORKER)
            if job.request.body in tokens and job.status.value == 'completed'
        }) == 2, timeout=40)
        calls = [call for call in model.history(WORKER, 'task') if set(call.markers) & set(tokens)]
        assert [call.markers for call in calls] == [(tokens[0],), (tokens[1],)]
        assert all(seed in call.seen and draft not in call.seen for call in calls)
        after = self.probe(WORKER)
        assert after['session_id'] == session and after['runtime_instance_id'] == before['runtime_instance_id']


class OpenCodeWorkerRestart(OpenCodeRestart):
    """Retire a real ACP worker, then wake the same conversation in the native TUI."""

    sleep_before_stop = True

    def write_config(self, **kwargs):
        super().write_config(**kwargs)
        target = self.root / '.ccb/ccb.config'
        worker = '\n[agents.beta.env]\nCCB_RESIDENCY = "auto"\n'
        target.write_text(target.read_text() + worker)
        self.auto_config += worker

    def round_trip(self, model):
        from provider_backends.residency.worker_handoff import handoff_path

        self.mount()
        before = self.launch_record()
        assert before['ccb_worker_mode'] == 'auto'
        seed = 'legacy-acp-opencode-' + uuid.uuid4().hex[:8]
        model.expect(WORKER, seed)
        self.ask(seed)
        self.wait('OpenCode ACP worker completed the seed turn', lambda: any(
            job.request.body == seed and job.status.value == 'completed'
            for job in self.app.dispatcher._job_store.list_agent(WORKER)
        ), timeout=55)
        session = exact_session(Path(before['opencode_data_home']), Path(before['work_dir']).resolve())
        if self.sleep_before_stop:
            slept = self.manual('sleep', WORKER)
            assert slept['last_result'] == 'ok', slept
        self.stop_project()
        receipt_path = handoff_path(self.app.paths, WORKER, 'opencode')
        receipt = json.loads(receipt_path.read_bytes())
        assert receipt['checkpoint']['session_id'] == receipt['guard_checkpoint']['session_id'] == session
        assert not receipt['frame']['screen'].strip()

        self.save_auto()
        self.mount(start=False)
        if self.sleep_before_stop:
            bad = {**receipt['guard_checkpoint'], 'revision': '0' * 64}
            atomic_write_json(receipt_path, {**receipt, 'guard_checkpoint': bad})
            try:
                self.start_project()
            except CcbdClientError as exc:
                assert 'guard_checkpoint_conflict' in str(exc), str(exc)
                assert self.launch_record()['ccb_worker_mode'] == 'auto'
            else:
                raise AssertionError('OpenCode migrated a worker with a mismatched guard')
            finally:
                atomic_write_json(receipt_path, receipt)
        self.start_project()
        launch = self.launch_record()
        assert launch['opencode_native_residency'] and 'ccb_worker_mode' not in launch
        assert launch['workspace_path'] == before['workspace_path']
        assert not receipt_path.exists()
        state = self.app.paths.agent_provider_state_dir(WORKER, 'opencode')
        assert not (state / 'residency-guard.json').exists()
        assert self.checkpoint(WORKER)['checkpoint'] == receipt['checkpoint']
        self.assert_sleeping_pane()
        self.ask_after_sleep(seed, session, model, 'never-submitted')


class OpenCodeResidentWorkerRestart(OpenCodeWorkerRestart):
    sleep_before_stop = False


if __name__ == '__main__':
    args = sys.argv[1:]
    variants = {'--worker': OpenCodeWorkerRestart, '--resident-worker': OpenCodeResidentWorkerRestart}
    variant = next((arg for arg in args if arg in variants), None)
    isolated_run(variants.get(variant, OpenCodeRestart), [arg for arg in args if arg != variant])
