"""Migrate real Pi terminal and mailbox workers through graceful project shutdown."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
import time
from unittest.mock import patch
import uuid

from omp_worker_fixture import WORKER, digest, isolated_run
from pi_native_pane_restart_smoke import PiNativeRestart
from ccbd import interactive_hibernation_restart
from ccbd.socket_client import CcbdClientError
from provider_backends.residency import worker_handoff
from storage.atomic import atomic_write_json


class PiWorkerRestart(PiNativeRestart):
    native_worker = True
    stop_asleep = True

    def settings(self, name):
        env, args = super().settings(name)
        if name == WORKER:
            env.update(CCB_RESIDENCY='auto', CCB_PI_NATIVE_TUI='1' if self.native_worker else '0')
        return env, args

    def run(self):
        self.write_legacy_config()
        sources = self.seed_provider_source()
        try:
            self.mount()
            old_launch = self.launch_record()
            assert old_launch['ccb_worker_mode'] == 'auto'
            seed = 'pi-worker-history-' + uuid.uuid4().hex[:8]
            self.seed_worker_turn(seed)
            original = self.wait('old Pi worker settled', lambda: self.original_session(seed))
            self.stop_worker(original)

            paths = self.app.paths
            path = worker_handoff.handoff_path(paths, WORKER, 'pi')
            state_dir = paths.agent_provider_state_dir(WORKER, 'pi')
            guard = state_dir / 'residency-guard.json'
            handoff = json.loads(path.read_bytes())
            checkpoint = handoff['checkpoint']
            assert guard.exists() and checkpoint['session_id'] == original['session_id']
            if self.native_worker:
                assert seed in handoff['frame']['screen']
            else:
                assert not handoff['frame']['screen'].strip()

            self.save_auto()
            self.mount(start=False)
            if self.stop_asleep:
                self.assert_transfer_retry(path, guard, handoff)
            self.start_project()
            launch = self.launch_record()
            assert launch['pi_native_residency'] is True and 'ccb_worker_mode' not in launch
            assert launch['workspace_path'] == old_launch['workspace_path']
            assert not path.exists() and not guard.exists()
            assert self.checkpoint(WORKER)['checkpoint'] == checkpoint
            self.assert_sleeping_pane()
            self.assert_frame(handoff['frame']['screen'])

            token = 'pi-worker-wake-' + uuid.uuid4().hex
            resumed = self.loop.expect(WORKER, token, hold=0)
            self.ask(token)
            self.wait('ask reached the migrated worker history', lambda: resumed.state == 'done')
            assert seed in resumed.primary.shape.raw
            self.wait('ask job completed', lambda: any(
                job.request.body == token and job.status.value == 'completed'
                for job in self.app.dispatcher._job_store.list_agent(WORKER)
            ))
            assert self.native(WORKER)['session_id'] == original['session_id']
            expected = [token] if self.native_worker else [seed, token]
            assert [turn.turn.marker for turn in self.loop.history(WORKER, 'task')] == expected
            live = self.wait('migrated Pi editor settled', lambda: self.ready_to_sleep() and self.ready_session())
            self.stop_project(live['pid'])
            self.mount()
            assert self.launch_record()['pi_native_residency'] is True
            reopened = self.wait('ordinary Pi route survived another full restart', self.ready_session)
            assert reopened['session_id'] == original['session_id']
            for source, fingerprint in sources.items():
                assert self.file_fingerprint(source) == fingerprint, source.name
        finally:
            self.unmount()
            self.cleanup()

    def seed_provider_source(self):
        sources = super().seed_provider_source()
        auth = self.root / '.pi/agent/auth.json'
        auth.write_text('{"fixture-local":{"type":"api_key","key":"isolated-test-only"}}')
        auth.chmod(0o600)
        return {**sources, auth: self.file_fingerprint(auth)}

    def save_auto(self):
        from cli.services.config_ui import _apply_candidate, _config_payload

        config = self.root / '.ccb/ccb.config'
        current = _config_payload(config)
        options = dict(config_path=config, project_root=self.root, path_layout=self.app.paths,
                       mutation_lock=threading.Lock())
        value, replacement = ('1', '0') if self.native_worker else ('0', '1')
        changed_agent = self.auto_config.replace(f'CCB_PI_NATIVE_TUI = "{value}"',
                                                 f'CCB_PI_NATIVE_TUI = "{replacement}"')
        status, result = _apply_candidate({'text': changed_agent, 'expected_digest': current['digest']}, **options)
        assert status == 409 and result['agents'] == [WORKER], result
        status, result = _apply_candidate({'text': self.auto_config, 'expected_digest': current['digest']}, **options)
        assert status == 200 and result['saved'], result
        assert WORKER in result['residency_changed_agents'], result
        self.stage('config panel saved Auto with the retired worker kept for migration')

    def seed_worker_turn(self, seed):
        if self.native_worker:
            self.wait('old Pi worker editor ready', self.ready_session)
            first = self.loop.expect(WORKER, seed, kind='direct', hold=0)
            self.type(WORKER, seed)
            self.wait('old Pi editor received the complete seed',
                      lambda: self.native(WORKER).get('draft_sha256') == digest(seed))
            self.press(WORKER, 'Enter')
        else:
            first = self.loop.expect(WORKER, seed, hold=0)
            self.ask(seed)
        self.wait('old Pi worker finished its native turn', lambda: first.state == 'done')
        if not self.native_worker:
            self.wait('old Pi worker completed the mailbox job', lambda: any(
                job.request.body == seed and job.status.value == 'completed'
                for job in self.app.dispatcher._job_store.list_agent(WORKER)
            ))

    def original_session(self, seed):
        from ccbd.services.dispatcher_runtime.residency_runtime.managed import Binding, status_of

        # The in-process daemon authenticates the worker exactly as the stop gate does.
        binding = Binding(self.app.dispatcher, WORKER)
        status = status_of(binding, binding.call('status'))
        if status['checkpoint'] and status['probe']['idle']:
            path = Path(status['checkpoint']['session_path'])
            if path.is_file() and seed in path.read_text():
                return dict(session_id=status['probe']['session_id'], pid=status['child'])
        return None

    def stop_worker(self, original):
        from provider_backends.residency.pi_tty import RECENT_S

        if self.native_worker:
            time.sleep(RECENT_S)  # The relay separately waits for the terminal keyboard to settle.
        if self.stop_asleep:
            slept = self.manual('sleep', WORKER)
            assert slept['state'] == 'hibernated' and slept['last_result'] == 'ok', slept
        self.stop_project(None if self.stop_asleep else original['pid'])

    def assert_transfer_retry(self, path, guard, handoff):
        bad = {**handoff['checkpoint'], 'revision': '0' * 64}
        atomic_write_json(path, {**handoff, 'checkpoint': bad})
        try:
            self.refuse_start()
            assert guard.exists() and self.launch_record()['ccb_worker_mode'] == 'auto'
        finally:
            atomic_write_json(path, handoff)

        def interrupt_publication(target, payload):
            if target == self.launch_record_path():
                raise OSError('interrupted before ordinary sidecar publication')
            atomic_write_json(target, payload)

        with patch.object(interactive_hibernation_restart, 'atomic_write_json', side_effect=interrupt_publication):
            self.refuse_start()
            assert guard.exists() and self.launch_record()['ccb_worker_mode'] == 'auto'
            assert self.checkpoint(WORKER)['handoff_from'] == handoff['binding']['launch']

        with patch.object(worker_handoff, 'retire_managed_guard', side_effect=OSError('interrupted before Pi guard removal')):
            self.refuse_start()
            assert guard.exists() and self.launch_record()['pi_native_residency'] is True

    def refuse_start(self):
        try:
            self.start_project()
        except CcbdClientError:
            return
        raise AssertionError('an invalid or interrupted worker handoff started')


class ResidentPiWorkerRestart(PiWorkerRestart):
    stop_asleep = False


class MailboxPiWorkerRestart(PiWorkerRestart):
    native_worker = False


class ResidentMailboxPiWorkerRestart(MailboxPiWorkerRestart):
    stop_asleep = False


if __name__ == '__main__':
    variants = {
        (): PiWorkerRestart,
        ('--resident',): ResidentPiWorkerRestart,
        ('--mailbox',): MailboxPiWorkerRestart,
        ('--mailbox', '--resident'): ResidentMailboxPiWorkerRestart,
    }
    args = sys.argv[1:]
    flags = tuple(sorted(arg for arg in args if arg in {'--resident', '--mailbox'}))
    isolated_run(variants[flags], [arg for arg in args if arg not in flags])
