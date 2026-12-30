"""Verify project-local native-pane hibernation with two same-named Agents."""
from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys

from omp_legacy_restart_smoke import LegacyRestart
from omp_worker_fixture import WORKER, isolated_run
from opencode_native_pane_restart_smoke import OpenCodeRestart
from pi_native_pane_restart_smoke import PiNativeRestart
from omp_fixture_classifier import Ledger, Provider
from storage.atomic import atomic_write_json


class TwoProjects:
    """Run both project daemons inside the same isolated host namespace."""

    provider = 'omp'

    def __init__(self, root, _loop):
        self.root = root

    def run(self):
        with ExitStack() as stack:
            processes = []
            peers = ('west', 'east')
            for name, other in (peers, peers[::-1]):
                project = self.root / f'w-{name}'
                project.mkdir()
                state = project / 'run.json'
                atomic_write_json(state, {'name': name, 'other': other, 'provider': self.provider})
                log = stack.enter_context((project / 'test.log').open('w'))
                child = stack.enter_context(subprocess.Popen(
                    [sys.executable, str(Path(__file__).resolve()), '--replacement', str(state)],
                    cwd=project, env=dict(os.environ, HOME=str(project), TMPDIR=str(project)),
                    stdout=log, stderr=subprocess.STDOUT,
                ))
                stack.callback(self.terminate, child)
                processes.append((name, child, log.name))
            for name, child, log in processes:
                try:
                    assert child.wait(150) == 0
                except (AssertionError, subprocess.TimeoutExpired) as exc:
                    raise RuntimeError(f'{name} project failed\n{Path(log).read_text()[-5000:]}') from exc
                print(f'{name}: {self.provider} kept its own native session and served its own ask once', flush=True)

    @staticmethod
    def terminate(child):
        if child.poll() is None:
            child.kill()

    def adopt(self, setup):
        peer = self.root.parent / f"w-{setup['other']}"
        name = setup['name']
        if setup['provider'] == 'opencode':
            OpenCodeProject(self.root, peer, name, setup['other']).run()
            return
        ledger = Ledger()
        model = Provider(ledger).start()
        rig = (PiNativeRestart if setup['provider'] == 'pi' else LegacyRestart)(self.root, ledger)
        try:
            self.test_project(rig, peer, name, setup['other'])
        finally:
            try:
                rig.unmount()
                rig.cleanup()
            finally:
                model.close()

    def unmount(self):
        # The isolated entrypoint calls this after adopt. The test owns its rig.
        pass

    def test_project(self, rig, peer, name, other):
        rig.write_legacy_config()
        original = rig.seed_provider_source()
        rig.mount()
        prior, marker = rig.seed_conversation()
        rig.stop_project(prior['pid'])
        (self.root / '.ccb/ccb.config').write_text(rig.auto_config)
        rig.mount()
        rig.wait('project editor settled after migration', rig.ready_to_sleep, timeout=40)
        assert rig.native(WORKER)['session_id'] == prior['session_id']
        outcome = rig.manual('sleep', WORKER)
        assert outcome['last_result'] == 'ok', outcome

        foreign = synchronize_sleep(rig, peer, marker, prior['session_id'])
        task = f'native-project-isolation-{name}'
        turn = rig.loop.expect(WORKER, task)
        rig.ask(task)
        rig.wait('local model received the queued ask after wake', lambda: turn.state == 'open')
        context = turn.primary.shape.raw
        assert marker in context and foreign['marker'] not in context
        assert f'native-project-isolation-{other}' not in context
        turn.release.set()
        rig.wait('local ask terminal result', lambda: any(
            job.request.body == task and job.status.value == 'completed'
            for job in rig.app.dispatcher._job_store.list_agent(WORKER)
        ))
        assert [item.turn.marker for item in rig.loop.history(WORKER, 'task')] == [task]
        assert rig.native(WORKER)['session_id'] == prior['session_id']
        assert all(rig.file_fingerprint(path) == fingerprint for path, fingerprint in original.items())


def synchronize_sleep(rig, peer, marker, session):
    saved = rig.checkpoint(WORKER)
    assert marker in saved['frame']['screen']
    assert saved['checkpoint']['session_id'] == session
    binding = rig.workers[WORKER]._binding()
    editor = getattr(binding, 'editor', None)
    own = dict(project_id=rig.app.project_id, socket=rig.sock, session=session, marker=marker,
               editor=str(editor) if editor else None)
    atomic_write_json(rig.root / 'sleeping.json', own)
    ready = peer / 'sleeping.json'
    rig.wait('both same-named agents hibernated', ready.exists, timeout=40)
    foreign = json.loads(ready.read_bytes())
    for field in ('project_id', 'socket', 'session', 'marker'):
        assert own[field] != foreign[field]
    if own['editor']:
        assert own['editor'] != foreign['editor']
    assert foreign['marker'] not in saved['frame']['screen']
    return foreign


class OpenCodeProject(OpenCodeRestart):
    def __init__(self, root, peer, name, other):
        super().__init__(root, None)
        self.peer, self.name, self.other = peer, name, other

    def assert_sleep_paths(self, seed, session, model):
        outcome = self.manual('sleep', WORKER)
        assert outcome['last_result'] == 'ok', outcome
        foreign = synchronize_sleep(self, self.peer, seed, session)
        task, wrong = (f'native-project-isolation-{name}' for name in (self.name, self.other))
        model.expect(WORKER, task, wrong, foreign['marker'])
        self.ask(task)
        self.wait('local ask terminal result', lambda: any(
            job.request.body == task and job.status.value == 'completed'
            for job in self.app.dispatcher._job_store.list_agent(WORKER)
        ))
        calls = [call for call in model.history(WORKER, 'task') if task in call.markers or wrong in call.markers]
        call, = calls
        assert call.markers == (task,) and seed in call.seen and foreign['marker'] not in call.seen
        assert self.probe(WORKER)['session_id'] == session


class PiProjects(TwoProjects):
    provider = 'pi'


class OpenCodeProjects(TwoProjects):
    provider = 'opencode'


if __name__ == '__main__':
    args = sys.argv[1:]
    options = {'--pi': PiProjects, '--opencode': OpenCodeProjects}
    fixture = next((options[arg] for arg in args if arg in options), TwoProjects)
    isolated_run(fixture, [arg for arg in args if arg not in options])
