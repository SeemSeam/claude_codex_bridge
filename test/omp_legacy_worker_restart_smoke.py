"""Move a real legacy OMP worker into a sleeping ordinary pane after a full stop."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from time import monotonic
from unittest.mock import patch
import uuid

from omp_legacy_restart_smoke import LegacyRestart
from omp_worker_fixture import WORKER, isolated_run
from ccbd import interactive_hibernation_restart
from ccbd.socket_client import CcbdClientError
from provider_backends.omp.worker_tty import RECENT_S
from provider_backends.residency.worker_handoff import handoff_path
from storage.atomic import atomic_write_json


class LegacyWorkerRestart(LegacyRestart):
    """An explicit legacy worker creates history before the project takes over its residency."""

    stop_asleep = True

    def settings(self, name):
        env, args = super().settings(name)
        if name == WORKER:
            env['CCB_OMP_WORKER'] = '1'
        return env, args

    def run(self):
        self.write_legacy_config()
        sources = self.seed_provider_source()
        try:
            self.mount()
            assert self.launch_record()['omp_worker_mode'] == 'auto'
            self.wait('old worker editor ready', self.ready_session)
            seed = 'legacy-worker-context-cedar-river'
            first = self.loop.expect(WORKER, seed, kind='direct', hold=0)
            self.type(WORKER, seed)
            self.press(WORKER, 'Enter')
            quiet_after = monotonic() + RECENT_S
            self.wait('old worker context reached the model', lambda: first.state == 'done')
            original = self.wait('old worker context persisted', lambda: self.persisted(seed))
            self.wait('worker keyboard idle', lambda: monotonic() >= quiet_after and self.worker_keyboard_idle())
            frame = self.screen()
            assert seed in frame
            if self.stop_asleep:
                slept = self.manual('sleep', WORKER)
                assert slept['state'] == 'hibernated' and slept['last_result'] == 'ok', slept
                frame = self.screen()
            self.stop_project(None if self.stop_asleep else original['pid'])
            path = handoff_path(self.app.paths, WORKER, 'omp')
            handoff = json.loads(path.read_bytes())
            checkpoint = handoff['checkpoint']
            assert checkpoint['session_id'] == original['session_id']
            sealed_frame = handoff['frame']['screen']
            assert seed in sealed_frame

            config = self.root / '.ccb/ccb.config'
            config.write_text(self.auto_config)
            self.mount(start=False)
            if self.stop_asleep:
                self.assert_retry(path, handoff)
            self.start_project()
            launch = self.launch_record()
            assert launch['omp_native_residency'] is True and 'omp_worker_mode' not in launch
            assert self.checkpoint(WORKER)['checkpoint'] == checkpoint and not path.exists()
            self.assert_sleeping_pane()
            assert not self.probe(WORKER)
            self.assert_frame(frame if self.stop_asleep else sealed_frame)
            token = 'legacy-worker-wake-' + uuid.uuid4().hex
            resumed = self.loop.expect(WORKER, token, hold=0)
            self.ask(token)
            self.wait('ask delivered after worker restart', lambda: resumed.state == 'done', timeout=120)
            assert seed in resumed.primary.shape.raw
            self.wait('resumed job completed', lambda: any(
                job.request.body == token and job.status.value == 'completed'
                for job in self.app.dispatcher._job_store.list_agent(WORKER)
            ))
            assert self.native(WORKER)['session_id'] == original['session_id']
            assert [turn.turn.marker for turn in self.loop.history(WORKER, 'task')] == [token]
            if self.stop_asleep:
                live = self.wait('resumed editor settled', lambda: self.probe(WORKER).get('ingress_ready')
                                 and self.ready_session())
                self.stop_project(live['pid'])
                self.mount()
                assert self.launch_record()['omp_native_residency'] is True
                reopened = self.wait('ordinary route survived another full restart', self.ready_session)
                assert reopened['session_id'] == original['session_id']
            for source, fingerprint in sources.items():
                assert self.file_fingerprint(source) == fingerprint, source.name
            print(json.dumps({'old_worker_session_preserved': True, 'prior_context_recovered': True,
                              'ask_delivered_once': True, 'restart_route': 'ordinary',
                              'retired_worker_frame_retained': True, 'initially_asleep': self.stop_asleep}), flush=True)
        finally:
            self.unmount()
            self.cleanup()

    def persisted(self, marker):
        current = self.ready_session()
        if current and current.get('session_file'):
            path = Path(current['session_file']).resolve()
            assert path.is_relative_to(self.root)
            if path.is_file() and marker in path.read_text():
                return current
        return None

    def worker_keyboard_idle(self):
        probe = self.worker_status(WORKER).get('probe') or {}
        return probe.get('state') == 'idle' and probe.get('editor_busy') is False

    def assert_retry(self, receipt_path, handoff):
        bad = {**handoff['checkpoint'], 'fingerprint': '0' * 64}
        atomic_write_json(receipt_path, {**handoff, 'checkpoint': bad})
        try:
            self.start_project()
        except CcbdClientError as exc:
            assert 'history_changed' in str(exc), str(exc)
            assert self.launch_record()['omp_worker_mode'] == 'auto'
        else:
            raise AssertionError('a corrupt handoff started')
        finally:
            atomic_write_json(receipt_path, handoff)

        def interrupt_publication(path, payload):
            if path == self.launch_record_path():
                raise OSError('injected before replacement sidecar publication')
            atomic_write_json(path, payload)

        with patch.object(interactive_hibernation_restart, 'atomic_write_json', side_effect=interrupt_publication):
            try:
                self.start_project()
            except CcbdClientError:
                assert self.launch_record()['omp_worker_mode'] == 'auto'
                assert self.checkpoint(WORKER)['handoff_from'] == handoff['binding']['launch']
            else:
                raise AssertionError('an interrupted handoff published')


class ResidentWorkerRestart(LegacyWorkerRestart):
    """A normal project shutdown settles a resident legacy worker before handing it off."""

    stop_asleep = False


if __name__ == '__main__':
    args = sys.argv[1:]
    fixture = ResidentWorkerRestart if '--resident' in args else LegacyWorkerRestart
    isolated_run(fixture, [arg for arg in args if arg != '--resident'])
